package budget

import "testing"

func TestCanonicalModelStripsOnlyKnownProviders(t *testing.T) {
	cases := []struct {
		in   string
		want string
	}{
		{"gpt-4o", "gpt-4o"},
		{"openai/gpt-4o", "gpt-4o"},
		{"OpenAI/gpt-4o", "gpt-4o"},
		{"openrouter/openai/gpt-4o", "gpt-4o"},
		{"openrouter/meta-llama/llama-3", "meta-llama/llama-3"},
		{"meta-llama/llama-3", "meta-llama/llama-3"},
		{"together/meta-llama/llama-3.1-70b", "meta-llama/llama-3.1-70b"},
		{"custom-org/custom-model", "custom-org/custom-model"},
		{"bedrock/arn:aws:bedrock:us-east-1:123:inference-profile/x", "bedrock/arn:aws:bedrock:us-east-1:123:inference-profile/x"},
	}
	for _, tc := range cases {
		got := CanonicalModel(tc.in)
		if got != tc.want {
			t.Errorf("CanonicalModel(%q) = %q, want %q", tc.in, got, tc.want)
		}
		if again := CanonicalModel(got); again != got {
			t.Errorf("CanonicalModel is not idempotent on %q: %q -> %q", tc.in, got, again)
		}
	}
}

func TestCanonicalPerModelMatchesTwoSlashModels(t *testing.T) {
	limits := CanonicalPerModel(map[string]float64{
		"meta-llama/llama-3": 10.0,
	})
	key := CanonicalModel("openrouter/meta-llama/llama-3")
	if got := limits[key]; got != 10.0 {
		t.Fatalf("limits[%q] = %v, want 10.0 (map=%v)", key, got, limits)
	}
}
