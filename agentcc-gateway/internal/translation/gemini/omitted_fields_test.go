package gemini_test

import (
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

// The level that a client asks for stays with the request, under either spelling.
func TestRequestToCanonicalKeepsTheLevel(t *testing.T) {
	for config, want := range map[string]string{
		`"generationConfig":{"thinkingConfig":{"thinkingLevel":"HIGH"}}`:                       "high",
		`"generation_config":{"thinking_config":{"thinking_level":"minimal"}}`:                 "minimal",
		`"generationConfig":{"thinkingConfig":{"thinkingLevel":"THINKING_LEVEL_UNSPECIFIED"}}`: "",
		`"generationConfig":{"thinkingConfig":{"thinkingBudget":1024}}`:                        "",
		`"generationConfig":{"temperature":1}`:                                                 "",
	} {
		req, _, err := gemini.New().RequestToCanonical([]byte(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}],` + config + `}`))
		if err != nil || req.Effort != want || len(req.Extra) != 0 {
			t.Errorf("%s: %q with %v, %v; want %q", config, req.Effort, req.Extra, err, want)
		}
	}
}

// A setting that the translation for another provider has no place for is named
// in the drops, under either spelling and never with the caller's own words.
func TestRequestToCanonicalNamesTheFieldsItLeavesOut(t *testing.T) {
	for _, tc := range []struct {
		name, fields string
		want         []string
	}{
		{"JSON names", `"labels":{"team":"a"},"generationConfig":{"thinkingConfig":{"thinkingLevel":"low","thinkingBudget":5},"seed":0,"presencePenalty":0.5,"responseLogprobs":true,"logprobs":2,"responseMimeType":"application/json","responseJsonSchema":{"type":"object"},"mediaResolution":"MEDIA_RESOLUTION_LOW"}`,
			[]string{"labels_unsupported", "thinking_config_unsupported", "seed_unsupported", "presence_penalty_unsupported", "response_logprobs_unsupported", "logprobs_unsupported", "media_resolution_unsupported"}},
		{"protobuf names", `"service_tier":"priority","generation_config":{"thinking_config":{"thinking_budget":0},"frequency_penalty":-1,"speech_config":{"language_code":"de-DE"}}`,
			[]string{"service_tier_unsupported", "thinking_config_unsupported", "frequency_penalty_unsupported", "speech_config_unsupported"}},
		{"a level, which each attempt sends or names", `"generationConfig":{"thinkingConfig":{"thinkingLevel":"HIGH","includeThoughts":true}}`, nil},
		{"values that ask for nothing", `"labels":{},"generationConfig":{"thinkingConfig":{},"seed":null,"presencePenalty":0,"responseLogprobs":false,"mediaResolution":"MEDIA_RESOLUTION_UNSPECIFIED","temperature":0.2}`, nil},
		{"unknown fields", `"madeUpField":1,"generationConfig":{"another made up field":2}`, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, drops, err := gemini.New().RequestToCanonical([]byte(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}],` + tc.fields + `}`))
			if err != nil || !slices.Equal(drops, tc.want) {
				t.Fatalf("drops = %v, %v; want %v", drops, err, tc.want)
			}
		})
	}
}
