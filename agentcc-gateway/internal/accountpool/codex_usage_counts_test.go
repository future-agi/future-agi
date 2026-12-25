package accountpool

import (
	"encoding/json"
	"testing"
)

// The counts of an answer are the provider's, and a count that it left out is not one.
func TestAccountUsageKeepsWhatWasReported(t *testing.T) {
	for raw, want := range map[string]struct {
		estimate       bool
		in, out, total int
	}{
		`{"input_tokens":1200,"output_tokens":400,"total_tokens":1600}`: {false, 1200, 400, 1600},
		`{"input_tokens":1200,"output_tokens":400}`:                     {false, 1200, 400, 1600},
		`{"input_tokens":1200,"total_tokens":1600}`:                     {true, 1200, 0, 1600},
	} {
		var u codexUsage
		if err := json.Unmarshal([]byte(raw), &u); err != nil {
			t.Fatal(err)
		}
		if got := codexUsageToModelUsage(&u); got.NeedsTokenEstimate() != want.estimate || got.PromptTokens != want.in || got.CompletionTokens != want.out || got.TotalTokens != want.total {
			t.Errorf("%s: %+v, needs an estimate: %v", raw, got, got.NeedsTokenEstimate())
		}
	}
}
