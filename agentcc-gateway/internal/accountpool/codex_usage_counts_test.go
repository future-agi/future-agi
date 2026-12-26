package accountpool

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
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
		`{"input_tokens":1200.0,"output_tokens":"400"}`:                 {false, 1200, 400, 1600},
		`[]`: {true, 0, 0, 0},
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

// The part of the input that was read from the provider's cache, and the part that was
// written to it, are known where the call is priced and where the usage goes out.
func TestAccountUsageKeepsTheCacheCounts(t *testing.T) {
	var u codexUsage
	if err := json.Unmarshal([]byte(`{"input_tokens":1200,"output_tokens":400,"input_tokens_details":{"cached_tokens":300,"cache_write_tokens":500}}`), &u); err != nil {
		t.Fatal(err)
	}
	got := codexUsageToModelUsage(&u)
	if got.PromptDetails.CachedTokens != 300 || got.PromptDetails.CacheWriteTokens != 500 || got.CachedTokens() != 300 || got.PromptTokensDetails == nil {
		t.Fatalf("%+v", got)
	}
	sent := *got
	sent.PromptDetails = models.PromptTokensDetails{}
	if sent.CacheWriteTokens() != 500 {
		t.Errorf("the usage that goes out has %s", *got.PromptTokensDetails)
	}
}
