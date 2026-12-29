package modeldb

import (
	"sync/atomic"
	"testing"
)

// PricedByFetchedList is about the list that was fetched or refreshed last: a price that
// only the bundled list or the config states is not one of its own.
func TestPricedByFetchedList(t *testing.T) {
	t.Cleanup(ResetRuntimeModels)
	var held atomic.Pointer[ModelDB]
	c := NewCatalogue(&held, nil)
	check := func(when string, want map[[2]string]bool) {
		t.Helper()
		for q, priced := range want {
			for name, db := range map[string]*ModelDB{"": held.Load(), " without managed": held.Load().WithoutManaged(), " with list prices": held.Load().WithListPrices()} {
				if got := db.PricedByFetchedList(q[0], q[1]); got != priced {
					t.Errorf("%s%s: %s at %s: %v, want %v", when, name, q[1], q[0], got, priced)
				}
			}
		}
	}
	opus, sonnet := [2]string{"anthropic", "claude-opus-5-6"}, [2]string{"anthropic", "claude-sonnet-5-6"}
	check("bundled", map[[2]string]bool{opus: false, sonnet: false})

	in := 1e-6
	price := PricingInfo{InputPerToken: in, OutputPerToken: in}
	c.Overlay(map[string]*ModelInfo{
		"claude-opus-5-6": {Provider: "anthropic", Mode: ModeChat, Pricing: price}, "claude-sonnet-5-6": {Provider: "anthropic", Mode: ModeChat},
		"gemini/gemini-helium": {Provider: "gemini", Mode: ModeChat, Pricing: price}, "azure/own-name": {Provider: "azure", Mode: ModeChat, Pricing: price},
	}, "https://prices.test")
	c.SetManaged(map[string]*ModelInfo{"managed/one": {Provider: "managed", Mode: ModeChat, Pricing: price}})
	c.SetOverrides(map[string]ModelOverride{"claude-sonnet-5-6": {Pricing: &PricingOverride{InputPerToken: &in, OutputPerToken: &in}}})
	check("fetched", map[[2]string]bool{
		opus: true, {"openrouter", "anthropic/claude-opus-5-6"}: true, {"google", "gemini-helium"}: true, {"azure", "own-name"}: true,
		sonnet: false, {"openai", "own-name"}: false, {"managed", "one"}: false, {"openai", ""}: false,
	})

	if _, err := ApplyRuntimeLiteLLM([]byte(`{"claude-sonnet-5-6":{"litellm_provider":"anthropic","mode":"chat","input_cost_per_token":1e-6,"output_cost_per_token":2e-6}}`), "test"); err != nil {
		t.Fatal(err)
	}
	c.UseRefreshed()
	check("refreshed", map[[2]string]bool{opus: false, sonnet: true})
	var none *ModelDB
	if none.PricedByFetchedList("anthropic", "claude-opus-5-6") {
		t.Error("no list at all prices a model")
	}
}
