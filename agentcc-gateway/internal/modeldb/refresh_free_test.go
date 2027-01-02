package modeldb

import "testing"

// A table refreshed at runtime states which models are free, as the bundled
// one does, and the bundled table's own marks do not reach it.
func TestRuntimeRefreshKeepsWhatIsStatedFree(t *testing.T) {
	t.Cleanup(ResetRuntimeModels)
	if !New(BaseModels(), nil).StatedFree("ollama/llama3", "ollama", "") {
		t.Fatal("fixture: ollama/llama3 is not stated free in the bundled list")
	}
	if _, err := ApplyRuntimeLiteLLM([]byte(`{
		"acme/paid": {"litellm_provider":"acme","mode":"chat","input_cost_per_token":1e-6,"output_cost_per_token":2e-6},
		"acme/gratis": {"litellm_provider":"acme","mode":"chat","input_cost_per_token":0,"output_cost_per_token":0}}`), "test"); err != nil {
		t.Fatal(err)
	}
	rate := 1e-6
	for name, db := range map[string]*ModelDB{
		"alone":               New(BaseModels(), nil),
		"with an override":    New(BaseModels(), map[string]ModelOverride{"operator/x": {Pricing: &PricingOverride{InputPerToken: &rate}}}),
		"with managed models": NewWithExtra(BaseModels(), map[string]*ModelInfo{"managed/x": {Provider: "managed"}}, nil),
	} {
		if !db.StatedFree("acme/gratis", "acme", "") {
			t.Errorf("%s: acme/gratis is no longer stated free", name)
		}
		if db.StatedFree("acme/paid", "acme", "") || db.StatedFree("ollama/llama3", "ollama", "") {
			t.Errorf("%s: a model this table does not state free reads as free", name)
		}
	}
	ResetRuntimeModels()
	if !New(BaseModels(), nil).StatedFree("ollama/llama3", "ollama", "") {
		t.Error("after a reset: ollama/llama3 is no longer stated free")
	}
}
