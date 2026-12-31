package billing

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestCompleteUsagePresence(t *testing.T) {
	estimate := models.MeasuredUsage(8, 3)
	estimate.Estimated = true
	for _, tc := range []struct {
		raw                string
		prompt, completion int
		estimated          bool
	}{
		{`{}`, 8, 3, true},
		{`{"prompt_tokens":0}`, 0, 3, true},
		{`{"completion_tokens":0}`, 8, 0, true},
		{`{"prompt_tokens":1000}`, 1000, 3, true},
		{`{"completion_tokens":500}`, 8, 500, true},
		{`{"prompt_tokens":0,"completion_tokens":0}`, 0, 0, false},
		{`{"prompt_tokens":10,"completion_tokens":5}`, 10, 5, false},
		{`{"cost":0}`, 0, 0, false},
		{`{"cost":0.001}`, 0, 0, false},
	} {
		t.Run(tc.raw, func(t *testing.T) {
			var reported models.Usage
			if err := json.Unmarshal([]byte(tc.raw), &reported); err != nil {
				t.Fatal(err)
			}
			before := reported
			got := CompleteUsage(&reported, estimate)
			if got.PromptTokens != tc.prompt || got.CompletionTokens != tc.completion || got.Estimated != tc.estimated || got.NeedsTokenEstimate() {
				t.Fatalf("incomplete estimate: %+v", got)
			}
			if reported.PromptTokens != before.PromptTokens || reported.CompletionTokens != before.CompletionTokens || reported.Estimated != before.Estimated {
				t.Fatal("mutated provider report")
			}
			if again := CompleteUsage(got, EstimateUsage(nil, 4000)); again != got {
				t.Fatal("re-estimated a completed reading")
			}
		})
	}
	got := CompleteUsage(&models.Usage{}, estimate)
	if got.NeedsTokenEstimate() || !got.Estimated || got.PromptTokens != 8 || got.CompletionTokens != 3 {
		t.Fatalf("literal skipped estimate: %+v", got)
	}
}

// The later output is added to a stated count, and to the thoughts alone when only they
// have one. A stated total can hold more than the two parts.
func TestAddLaterOutput(t *testing.T) {
	input, output := 1000, 5
	stated := models.NewUsage(&input, &output)
	stated.TotalTokens = 9005
	thoughts := models.NewUsage(&input, nil)
	thoughts.SetCompletionTokenFloor(7)
	for name, tc := range map[string]struct {
		reported                *models.Usage
		prompt, completion, sum int
	}{
		"a count":           {stated, 1000, 15, 9005},
		"thoughts alone":    {thoughts, 1000, 17, 1017},
		"the input alone":   {models.NewUsage(&input, nil), 1000, 10, 1010},
		"nothing is stated": {nil, 0, 10, 10},
	} {
		u := AddLaterOutput(tc.reported, 40)
		if u.PromptTokens != tc.prompt || u.CompletionTokens != tc.completion || u.TotalTokens != tc.sum || !u.Estimated || !u.HasCompletionTokens() || u.HasPromptTokens() != (tc.prompt > 0) {
			t.Errorf("%s: %+v, want %d, %d and %d in all, as an estimate", name, u, tc.prompt, tc.completion, tc.sum)
		}
	}
	if stated.CompletionTokens != 5 || stated.Estimated {
		t.Errorf("the reported usage changed: %+v", stated)
	}
}
