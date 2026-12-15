package modeldb

import (
	"math"
	"testing"
)

func TestFrontierCatalogCompletenessAndPricing(t *testing.T) {
	bundled, err := parseLiteLLM(liteLLMData, false)
	if err != nil {
		t.Fatalf("parseLiteLLM(liteLLMData) error: %v", err)
	}
	db := New(bundled, nil)

	cases := []struct {
		model       string
		wantInMTok  float64
		wantOutMTok float64
		wantMinCtx  int
		wantVision  bool
	}{
		{"gpt-6.2-sol", 2.0, 10.0, 1048576, true},
		{"gpt-6.2-astra", 4.0, 20.0, 1048576, true},
		{"claude-fable-5.2", 8.0, 40.0, 1000000, true},
		{"claude-mythos-5.2", 15.0, 75.0, 1000000, true},
		{"gemini-4-neon", 3.0, 15.0, 1048576, true},
		{"gemini/gemini-4-argon", 4.0, 20.0, 1048576, true},
		{"gpt-5.6-sol", 5.0, 30.0, 922000, true},
		{"deepseek-v4.1-flash", 0.30, 1.20, 1048576, true},
		{"deepseek-v4.1-flash-1017", 0.30, 1.20, 1048576, true},
		{"grok-4.7", 2.0, 6.0, 500000, true},
	}

	for _, tc := range cases {
		t.Run(tc.model, func(t *testing.T) {
			info, ok := db.Get(tc.model)
			if !ok || info == nil {
				t.Fatalf("model %q missing from bundled modeldb", tc.model)
			}
			gotIn := info.Pricing.InputPerToken * 1_000_000
			gotOut := info.Pricing.OutputPerToken * 1_000_000
			if math.Abs(gotIn-tc.wantInMTok) > 1e-6 || math.Abs(gotOut-tc.wantOutMTok) > 1e-6 {
				t.Errorf("model %q pricing = ($%.4f/$%.4f per 1M), want ($%.4f/$%.4f)",
					tc.model, gotIn, gotOut, tc.wantInMTok, tc.wantOutMTok)
			}
			if info.MaxInputTokens < tc.wantMinCtx {
				t.Errorf("model %q max_input_tokens = %d, want >= %d",
					tc.model, info.MaxInputTokens, tc.wantMinCtx)
			}
			if tc.wantVision && !info.Capabilities.Vision {
				t.Errorf("model %q vision = false, want true", tc.model)
			}
		})
	}
}
