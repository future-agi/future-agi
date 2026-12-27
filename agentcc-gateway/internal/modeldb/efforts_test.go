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
			got = append(got, EffortFor(models[name], name, level))
		}
		if !slices.Equal(got, want) {
			t.Errorf("%s: %q, want %q", name, got, want)
		}
	}
	for _, tc := range []struct {
		info         *ModelInfo
		model, level string
		want         bool
	}{
		{models["marks"], "marks", "low", true}, {models["silent"], "silent", "low", true}, {nil, "nobody-knows-it", "low", true},
		{&ModelInfo{OwnEffort: "medium"}, "gpt-5.2", "medium", false}, {&ModelInfo{OwnEffort: "medium"}, "gpt-5.2", "high", true}, // the table first
		{nil, "openai/gpt-5.2", "low", true}, {nil, "gpt-5.4-mini", "low", true}, {nil, "openai/gpt-5.6-sol", "medium", false}, {nil, "gpt-5.6", "high", true},
		{nil, "gpt-6.3-astra", "medium", false}, {nil, "o3", "low", false}, {nil, "openai/gpt-oss-120b", "medium", false}, {nil, "deepseek-v4-pro", "high", false},
		{nil, "gpt-5-pro", "low", true}, {nil, "gpt-5.2-codex", "low", true}, {nil, "gpt-55", "low", true},
	} {
		if got := WorksLonger(tc.info, tc.model, tc.level); got != tc.want {
			t.Errorf("%s at %s does more than by itself = %t", tc.model, tc.level, got)
		}
	}
	known := &ModelInfo{Capabilities: CapabilityFlags{Reasoning: true}}
	for _, info := range []*ModelInfo{nil, known} { // with and without an entry of the table
		if EffortFor(info, "openai/gpt-6.3-astra", "max") != "max" || EffortFor(info, "gpt-6.3-astra", "minimal") != "low" {
			t.Error("GPT-6 is not asked for the levels of its page")
		}
	}
	if EffortFor(nil, "nobody-knows-it", "low") != "" {
		t.Error("an unknown model has a level")
	}
}
