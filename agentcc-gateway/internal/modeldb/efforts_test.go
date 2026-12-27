package modeldb

import (
	"slices"
	"testing"
)

// The table says which levels a model takes in two ways, or not at all. What a client asks
// for becomes that level or the next lower one, and never "none".
func TestEffortsOfAModel(t *testing.T) {
	models, err := parseLiteLLM([]byte(`{
		"list": {"mode":"chat","input_cost_per_token":1e-6,"supports_reasoning":true,"reasoning_effort_levels":["none","high"]},
		"marks": {"mode":"chat","input_cost_per_token":1e-6,"supports_reasoning":true,"supports_xhigh_reasoning_effort":true,"supports_minimal_reasoning_effort":false,"default_reasoning_effort":"none"},
		"no low": {"mode":"chat","input_cost_per_token":1e-6,"supports_reasoning":true,"supports_low_reasoning_effort":false},
		"silent": {"mode":"chat","input_cost_per_token":1e-6,"supports_reasoning":true},
		"none": {"mode":"chat","input_cost_per_token":1e-6}
	}`))
	if err != nil {
		t.Fatal(err)
	}
	asked := []string{"minimal", "low", "medium", "high", "xhigh", "max", "none", "much"}
	for name, want := range map[string][]string{
		"list":   {"", "", "", "high", "high", "high", "", ""},
		"marks":  {"low", "low", "medium", "high", "xhigh", "xhigh", "", ""},
		"no low": {"", "", "medium", "high", "high", "high", "", ""},
		"silent": {"low", "low", "medium", "high", "high", "high", "", ""},
		"none":   {"", "", "", "", "", "", "", ""},
	} {
		var got []string
		for _, level := range asked {
			got = append(got, models[name].EffortFor(level))
		}
		if !slices.Equal(got, want) {
			t.Errorf("%s: %q, want %q", name, got, want)
		}
	}
	own := &ModelInfo{OwnEffort: "medium"}
	if !models["marks"].WorksLonger("low") || !models["silent"].WorksLonger("low") || !(*ModelInfo)(nil).WorksLonger("low") || own.WorksLonger("medium") || !own.WorksLonger("high") {
		t.Error("what takes longer than a model does by itself is wrong")
	}
	if (*ModelInfo)(nil).EffortFor("low") != "" {
		t.Error("an unknown model has a level")
	}
}
