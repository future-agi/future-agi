package cohere

import (
	"encoding/json"
	"testing"
)

// Cohere says its cached tokens as a double beside the token counts, and they
// are among the input tokens.
func TestCohereCachedTokens(t *testing.T) {
	for body, want := range map[string]int{
		`{"tokens":{"input_tokens":300,"output_tokens":5},"cached_tokens":200.0}`: 200,
		`{"tokens":{"input_tokens":300,"output_tokens":5},"cached_tokens":900}`:   300,
		`{"tokens":{"input_tokens":300,"output_tokens":5}}`:                       0,
	} {
		var usage cohereUsage
		if err := json.Unmarshal([]byte(body), &usage); err != nil {
			t.Fatalf("%s: %v", body, err)
		}
		if got := usage.toUsage(); got.PromptTokens != 300 || got.CompletionTokens != 5 || got.CachedTokens() != want || got.PromptDetails.CachedTokens != want {
			t.Errorf("%s: prompt %d, completion %d, cached %d and %d, want 300, 5 and %d", body, got.PromptTokens, got.CompletionTokens, got.CachedTokens(), got.PromptDetails.CachedTokens, want)
		}
	}
}

// The cached tokens are a part of the input that is counted, and that is the
// lower of the billed units and all tokens.
func TestCohereCachedTokensStayWithinTheBilledInput(t *testing.T) {
	var usage cohereUsage
	if err := json.Unmarshal([]byte(`{"billed_units":{"input_tokens":5,"output_tokens":4},"tokens":{"input_tokens":71,"output_tokens":9},"cached_tokens":64}`), &usage); err != nil {
		t.Fatal(err)
	}
	if got := usage.toUsage(); got.PromptTokens != 5 || got.CompletionTokens != 4 || got.CachedTokens() != 5 || got.TotalTokens != 9 {
		t.Errorf("prompt %d, completion %d, cached %d, total %d", got.PromptTokens, got.CompletionTokens, got.CachedTokens(), got.TotalTokens)
	}
}
