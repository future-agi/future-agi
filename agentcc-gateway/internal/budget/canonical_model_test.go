package budget

import (
	"strings"
	"testing"
)

func providerSet(names ...string) func(string) bool {
	return func(prefix string) bool {
		for _, name := range names {
			if strings.EqualFold(name, prefix) {
				return true
			}
		}
		return false
	}
}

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

func TestCanonicalModelWithProviders(t *testing.T) {
	cases := []struct {
		name      string
		providers []string
		in        string
		want      string
	}{
		{"custom connection bare model", []string{"my-connection"}, "my-connection/gpt-4o-mini", "gpt-4o-mini"},
		{"custom connection case-insensitive", []string{"My-Connection"}, "my-connection/gpt-4o-mini", "gpt-4o-mini"},
		{"mixed-case call against lowercase custom connection", []string{"my-connection"}, "My-Connection/gpt-4o-mini", "gpt-4o-mini"},
		{"custom connection with suffix", []string{"openai-2", "openai_eu"}, "openai-2/gpt-4o-mini", "gpt-4o-mini"},
		{"custom proxy chained with known provider", []string{"my-connection"}, "my-connection/openai/gpt-4o-mini", "gpt-4o-mini"},
		{"custom router preserves unconfigured maker namespace", []string{"my-router"}, "my-router/meta-llama/llama-3", "meta-llama/llama-3"},
		{"unconfigured custom prefix stays intact", []string{"my-connection"}, "other-connection/gpt-4o-mini", "other-connection/gpt-4o-mini"},
		{"unconfigured maker namespace stays distinct from bare leaf", []string{"my-router"}, "meta-llama/llama-3", "meta-llama/llama-3"},
		{"connection named like maker strips cleanly", []string{"meta-llama", "openrouter"}, "meta-llama/llama-3", "llama-3"},
		{"router plus connection named like maker stays consistent", []string{"meta-llama", "openrouter"}, "openrouter/meta-llama/llama-3", "llama-3"},
		{"other maker stays distinct when one maker is a connection", []string{"meta-llama", "openrouter"}, "openrouter/qwen/llama-3", "qwen/llama-3"},
		{"connection named like known provider", []string{"openai"}, "openai/gpt-4o", "gpt-4o"},
		{"bedrock ARN preserved verbatim with custom connection", []string{"my-bedrock"}, "my-bedrock/arn:aws:bedrock:us-east-1:123:inference-profile/x", "my-bedrock/arn:aws:bedrock:us-east-1:123:inference-profile/x"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			match := providerSet(tc.providers...)
			got := CanonicalModelWithProviders(tc.in, match)
			if got != tc.want {
				t.Errorf("CanonicalModelWithProviders(%q, %v) = %q, want %q", tc.in, tc.providers, got, tc.want)
			}
			if again := CanonicalModelWithProviders(got, match); again != got {
				t.Errorf("CanonicalModelWithProviders is not idempotent on %q: %q -> %q", tc.in, got, again)
			}
		})
	}
}

func TestCanonicalPerModelAndBookingWithProviders(t *testing.T) {
	match := providerSet("my-connection", "my-router")

	limits := CanonicalPerModelWithProviders(map[string]float64{
		"my-connection/m1":       10.0,
		"m1":                     5.0,
		"my-router/meta-llama/m": 7.0,
	}, match)
	if got := limits["m1"]; got != 5.0 {
		t.Fatalf("limits[m1] = %v, want lower limit 5.0 (map=%v)", got, limits)
	}
	if got := limits["meta-llama/m"]; got != 7.0 {
		t.Fatalf("limits[meta-llama/m] = %v, want 7.0 (map=%v)", got, limits)
	}

	if got := BookingModelWithProviders(limits, "my-connection/m1", "", match); got != "m1" {
		t.Fatalf("BookingModelWithProviders direct = %q, want m1", got)
	}
	if got := BookingModelWithProviders(map[string]float64{"my-connection/alias": 5}, "alias", "my-connection/deploy", match); got != "alias" {
		t.Fatalf("BookingModelWithProviders capped requested = %q, want alias", got)
	}
	if got := BookingModelWithProviders(map[string]float64{"alias": 50, "my-connection/deploy": 5}, "alias", "my-connection/deploy", match); got != "deploy" {
		t.Fatalf("BookingModelWithProviders both capped = %q, want deploy", got)
	}

	nilLimits := CanonicalPerModelWithProviders(map[string]float64{
		"openai/m1":               10.0,
		"m1":                      5.0,
		"openrouter/meta-llama/m": 7.0,
	}, nil)
	baseLimits := CanonicalPerModel(map[string]float64{
		"openai/m1":               10.0,
		"m1":                      5.0,
		"openrouter/meta-llama/m": 7.0,
	})
	if len(nilLimits) != len(baseLimits) || nilLimits["m1"] != 5.0 || nilLimits["meta-llama/m"] != 7.0 {
		t.Fatalf("CanonicalPerModelWithProviders(nil) = %v, want %v", nilLimits, baseLimits)
	}
}

func TestIsKnownModelProvider(t *testing.T) {
	for _, known := range []string{"openai", "OpenAI", "anthropic", "openrouter", "BEDROCK"} {
		if !IsKnownModelProvider(known) {
			t.Errorf("IsKnownModelProvider(%q) = false, want true", known)
		}
	}
	for _, custom := range []string{"", "my-connection", "meta-llama", "openai-2", "my/nested"} {
		if IsKnownModelProvider(custom) {
			t.Errorf("IsKnownModelProvider(%q) = true, want false", custom)
		}
	}
}
