package accountpool

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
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

// A stream that fails after a part of the answer tells what it used until then. One that
// fails before that, or tells no count, tells nothing.
func TestAFailedAccountStreamTellsWhatItUsed(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)
	const text = "data: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\n"
	const call = "data: {\"type\":\"response.output_item.added\",\"item\":{\"id\":\"f\",\"type\":\"function_call\",\"call_id\":\"c\",\"name\":\"f\"}}\n\n"
	const failed = "data: {\"type\":\"response.failed\",\"response\":{\"id\":\"resp_1\",\"usage\":%s}}\n\n"
	const counts = `{"input_tokens":1200,"output_tokens":400}`
	for name, tc := range map[string]struct {
		before, usage string
		want          int
	}{
		"after text":      {text, counts, 1600},
		"after a call":    {call, counts, 1600},
		"at once":         {"", counts, 0},
		"without a count": {text, `{}`, 0},
		"without a usage": {text, `null`, 0},
	} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = fmt.Fprintf(w, tc.before+failed, tc.usage)
		}))
		defer srv.Close()
		chunks, errs := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client()).StreamChatCompletion(t.Context(), &models.ChatCompletionRequest{
			Model: "openai/gpt-5.3-codex", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}, Stream: true,
		})
		for range chunks {
		}
		var failure *models.APIError
		if err := <-errs; !errors.As(err, &failure) {
			t.Errorf("%s: %v, want the provider's error", name, err)
			continue
		}
		got := 0
		if failure.BillingEvidence != nil {
			got = failure.BillingEvidence.Usage.TotalTokens
		}
		if got != tc.want {
			t.Errorf("%s: %d tokens, want %d", name, got, tc.want)
		}
	}
}
