package gemini_test

import (
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

// A setting that the translation for another provider has no place for is named
// in the drops, under either spelling and never with the caller's own words.
func TestRequestToCanonicalNamesTheFieldsItLeavesOut(t *testing.T) {
	for _, tc := range []struct {
		name, fields string
		want         []string
	}{
		{"JSON names", `"labels":{"team":"a"},"generationConfig":{"thinkingConfig":{"thinkingLevel":"low"},"seed":0,"presencePenalty":0.5,"responseLogprobs":true,"logprobs":2,"responseMimeType":"application/json","responseJsonSchema":{"type":"object"},"mediaResolution":"MEDIA_RESOLUTION_LOW"}`,
			[]string{"labels_unsupported", "thinking_config_unsupported", "seed_unsupported", "presence_penalty_unsupported", "response_logprobs_unsupported", "logprobs_unsupported", "response_json_schema_unsupported", "media_resolution_unsupported"}},
		{"protobuf names", `"service_tier":"priority","generation_config":{"thinking_config":{"thinking_budget":0},"frequency_penalty":-1,"speech_config":{"language_code":"de-DE"}}`,
			[]string{"service_tier_unsupported", "thinking_config_unsupported", "frequency_penalty_unsupported", "speech_config_unsupported"}},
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
