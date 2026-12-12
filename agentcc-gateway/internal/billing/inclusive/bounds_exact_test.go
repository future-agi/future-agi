package inclusive

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Independent integer-micro goldens: two candidates, the listed context bound,
// 64 output tokens per candidate, zero image occurrences. Expired cards remain
// useful arithmetic fixtures; this test does not grant lifecycle eligibility.
func TestR601PerIDExactAdmissionMicros(t *testing.T) {
	want := map[string]int64{
		"google/gemini-4-argon": 4195584, "google/gemini-4-argon:batch": 2097792,
		"google/gemini-3.8-flash": 1730678, "google/gemini-3.8-flash:batch": 786672,
		"google/gemini-3.7-flash": 1573344, "google/gemini-3.7-flash:batch": 786672,
		"google/gemini-3.6-flash": 1573344, "google/gemini-3.6-flash:batch": 786672,
		"google/gemini-3.5-flash-lite": 629466, "google/gemini-3.5-flash-lite:batch": 314733,
		"google/gemini-3-pro-image": 525824,
		"google/gemini-3.5-flash":   3146880, "google/gemini-3.5-flash:batch": 1573440,
		"google/gemini-3.1-flash-lite": 524480, "google/gemini-3.1-flash-lite:batch": 262240,
		"~google/gemini-pro-latest": 4195584, "~google/gemini-flash-latest": 1573344,
		"google/lyria-3-pro-preview": 160000, "google/lyria-3-clip-preview": 80000,
		"google/gemini-3.1-flash-lite-preview":      524480,
		"google/gemini-3.1-pro-preview-customtools": 4195840,
		"google/gemini-3.1-pro-preview":             4195840, "google/gemini-3.1-pro-preview:batch": 2097920,
		"google/gemini-3-flash-preview": 1048960, "google/gemini-3-flash-preview:batch": 524480,
		"google/gemini-3-pro-image-preview": 263680, "google/gemini-2.5-flash-image": 19981,
		"google/gemini-2.5-flash-lite": 209766, "google/gemini-2.5-flash-lite:batch": 104883,
		"google/gemini-2.5-flash": 629466, "google/gemini-2.5-flash:batch": 314733,
		"google/gemini-2.5-pro": 2622720, "google/gemini-2.5-pro:batch": 1311360,
		"google/gemini-2.5-pro-preview": 2622720,
	}
	all, _, err := catalog.BundledOpenRouter()
	if err != nil {
		t.Fatal(err)
	}
	for id, expected := range want {
		t.Run(id, func(t *testing.T) {
			m := all[id]
			if m == nil {
				t.Fatal("listing missing")
			}
			m.InclusiveEnabled = true
			n, out := 2, 64
			hold, err := Bound(&models.ChatCompletionRequest{Model: id, N: &n, MaxTokens: &out}, m.InclusivePrice(catalog.SourceOpenRouter))
			if err != nil || hold != expected {
				t.Fatalf("hold=%d want=%d error=%v", hold, expected, err)
			}
		})
	}
}
