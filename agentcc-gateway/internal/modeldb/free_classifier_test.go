package modeldb

import (
	"sync/atomic"
	"testing"
)

// A safety model that the list states free is free in a chat call, like any other free
// row: with no price at all it would use up a hard budget. One without a price is not.
func TestAFreeSafetyModelIsStatedFree(t *testing.T) {
	const free, paid = "nvidia/nemotron-3.5-content-safety:free", "nvidia/nemotron-3.5-content-safety"
	var held atomic.Pointer[ModelDB]
	c := NewCatalogue(&held, nil)
	check := func(when string) {
		t.Helper()
		db := held.Load()
		if !db.StatedFree(free, "openrouter", "") || db.StatedFree(paid, "openrouter", "") {
			t.Errorf("%s: the free one %v, the paid one %v", when, db.StatedFree(free, "openrouter", ""), db.StatedFree(paid, "openrouter", ""))
		}
	}
	check("bundled")
	zero := make(priceDeclarations)
	fetched, err := loadLiteLLM([]byte(`{
		"openrouter/`+free+`": {"litellm_provider":"openrouter","mode":"chat","input_cost_per_token":0,"output_cost_per_token":0},
		"openrouter/`+paid+`": {"litellm_provider":"openrouter","mode":"chat","input_cost_per_token":2e-7,"output_cost_per_token":2e-7},
		"acme/content-safety": {"litellm_provider":"acme","mode":"chat"}}`), true, zero)
	if err != nil {
		t.Fatal(err)
	}
	c.overlay(fetched, zero, "https://prices.test")
	check("fetched")
	if held.Load().StatedFree("content-safety", "acme", "") {
		t.Error("a row without a price is not free")
	}
}
