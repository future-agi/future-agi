package modeldb

import (
	"context"
	"encoding/json"
	"math"
	"strings"
	"testing"
	"time"
)

// Calls at the prices of https://developers.openai.com/api/docs/pricing, read
// on 2026-12-23. An own-key call reads "openai/<model>" first, and a fetched
// list that lacks that entry leaves the bundled one in place.
func TestOpenAIModelsCostTheListedPrice(t *testing.T) {
	const newer = `,"gpt-5.6-sol":{"litellm_provider":"openai","mode":"chat","input_cost_per_token":5e-6,"output_cost_per_token":3e-5}}`
	f := newFakeCatalogue(t, strings.TrimSuffix(catalogueJSON(60, 1e-6), "}")+newer)
	s, fetched, _ := newTestSyncer(f.URL, 100)
	s.syncOnce(context.Background(), time.Second)
	if _, ok := fetched.Load().Get("fetched-7"); !ok {
		t.Fatal("the fetched list is not in use")
	}

	for name, db := range map[string]*ModelDB{"bundled": New(BundledModels, nil), "after a fetch": fetched.Load()} {
		for _, tc := range []struct {
			name, model string
			in, out     int
			opts        CostOptions
			want        float64
		}{
			{"a short prompt", "gpt-5.6-sol", 100_000, 1_000, CostOptions{}, 0.53},
			{"a prompt over 272k tokens", "gpt-5.6-sol", 300_000, 1_000, CostOptions{}, 3.045},
			{"a cache read", "gpt-5.6-sol", 100_000, 0, CostOptions{ReadTokens: 100_000}, 0.05},
			{"a cache read over 272k tokens", "gpt-5.6-sol", 300_000, 0, CostOptions{ReadTokens: 300_000}, 0.3},
			{"a cache write", "gpt-5.6-sol", 100_000, 0, CostOptions{WriteTokens: 100_000}, 0.625},
			{"a cache write over 272k tokens", "gpt-5.6-sol", 300_000, 0, CostOptions{WriteTokens: 300_000}, 3.75},
			{"the alias of gpt-5.6-sol", "gpt-5.6", 100_000, 1_000, CostOptions{}, 0.53},
			{"the alias over 272k tokens", "gpt-5.6", 300_000, 1_000, CostOptions{}, 3.045},
			{"a prompt over 272k tokens", "gpt-6.2-sol", 300_000, 1_000, CostOptions{}, 1.215},
		} {
			price, ok := db.ProviderPricing(tc.model, "openai", "openai")
			if !ok {
				t.Errorf("%s: %s is not listed", name, tc.model)
				continue
			}
			if got := price.Calculate(tc.in, tc.out, tc.opts); math.Abs(got-tc.want) > 1e-9 {
				t.Errorf("%s, %s: %s costs $%v, want $%v", name, tc.name, tc.model, got, tc.want)
			}
		}
	}
}

// OpenAI states its other rates as multiples of the normal ones. A row that
// breaks them has a price that was changed in only some of its fields.
func TestBundledOpenAIRatesKeepTheirRatios(t *testing.T) {
	var rows map[string]struct {
		Provider    string   `json:"litellm_provider"`
		In          *float64 `json:"input_cost_per_token"`
		Out         *float64 `json:"output_cost_per_token"`
		Read        *float64 `json:"cache_read_input_token_cost"`
		Write       *float64 `json:"cache_creation_input_token_cost"`
		HalfDay     *float64 `json:"cache_creation_input_token_cost_above_12hr"`
		LongIn      *float64 `json:"input_cost_per_token_above_272k_tokens"`
		LongOut     *float64 `json:"output_cost_per_token_above_272k_tokens"`
		LongRead    *float64 `json:"cache_read_input_token_cost_above_272k_tokens"`
		LongWrite   *float64 `json:"cache_creation_input_token_cost_above_272k_tokens"`
		LongHalfDay *float64 `json:"cache_creation_input_token_cost_above_12hr_above_272k_tokens"`
	}
	if err := json.Unmarshal(liteLLMData, &rows); err != nil {
		t.Fatal(err)
	}
	exceptions := map[string]bool{
		// Lists its cache read price as a write price.
		"ft:gpt-4o-2024-11-20": true,
		// Input and output are at half of OpenAI's price, the cache write is
		// not. Remove both when the rows are corrected.
		"gpt-6.2-astra":        true,
		"openai/gpt-6.2-astra": true,
	}
	checked := 0
	for key, r := range rows {
		if r.Provider != "openai" || exceptions[key] {
			continue
		}
		seen := false
		for _, c := range []struct {
			name       string
			rate, base *float64
			times      float64
		}{
			{"input over 272k tokens", r.LongIn, r.In, 2},
			{"output over 272k tokens", r.LongOut, r.Out, 1.5},
			{"cache read over 272k tokens", r.LongRead, r.Read, 2},
			{"cache write", r.Write, r.In, 1.25},
			{"cache write over 272k tokens", r.LongWrite, r.Write, 2},
			{"12-hour cache write", r.HalfDay, r.In, 2.5},
			{"12-hour cache write over 272k tokens", r.LongHalfDay, r.HalfDay, 2},
		} {
			if c.rate == nil || c.base == nil {
				continue
			}
			seen = true
			if want := *c.base * c.times; math.Abs(*c.rate-want) > want*1e-6 {
				t.Errorf("%s: %s is $%.4g per million, want %v times $%.4g", key, c.name, *c.rate*1e6, c.times, *c.base*1e6)
			}
		}
		if seen {
			checked++
		}
	}
	if checked < 40 {
		t.Fatalf("checked %d rows, want at least 40", checked)
	}
}

// Both names of a model are the same call to OpenAI.
func TestBundledOpenAINamesHaveOnePrice(t *testing.T) {
	checked := 0
	for key, own := range BundledModels {
		id, ok := strings.CutPrefix(key, "openai/")
		plain := BundledModels[id]
		if !ok || plain == nil || plain.Provider != "openai" {
			continue
		}
		checked++
		for _, n := range []int{100_000, 300_000} {
			for name, opts := range map[string]CostOptions{"plain": {}, "read": {ReadTokens: n}, "write": {WriteTokens: n}} {
				if a, b := own.Pricing.Calculate(n, 1_000, opts), plain.Pricing.Calculate(n, 1_000, opts); math.Abs(a-b) > 1e-9 {
					t.Errorf("%s, %s call of %d tokens: $%v, but %s costs $%v", key, name, n, a, id, b)
				}
			}
		}
	}
	if checked < 16 {
		t.Fatalf("checked %d models, want at least 16", checked)
	}
}
