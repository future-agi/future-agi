package modeldb

import (
	"math"
	"testing"
)

func TestAllZeroTiersDeclareFree(t *testing.T) {
	// Positive tier boundaries describe quantities, not charges.
	raw := []byte(`{"tiered":{"input_cost_per_token":0,"output_cost_per_token":0,"tiered_pricing":[{"range":[0,200000],"input_cost_per_token":0,"output_cost_per_token":0},{"range":[200000,500000],"cache_read_input_token_cost":0,"output_cost_per_token":0}]}}`)
	declared := make(priceDeclarations)
	models, err := loadLiteLLM(raw, true, declared)
	if err != nil {
		t.Fatal(err)
	}
	if !newWithZero(models, nil, declared).StatedFree("tiered", "", "") {
		t.Fatal("expected catalogue for zero prices in every tier")
	}
}

func TestFlatAboveThresholdTiersApply(t *testing.T) {
	cases := []struct {
		name      string
		raw       string
		threshold int
		baseIn    float64
		baseOut   float64
		tierIn    float64
		tierOut   float64
		tierRead  float64
	}{
		{
			name:      "above_128k",
			raw:       `{"m":{"input_cost_per_token":1e-6,"output_cost_per_token":2e-6,"input_cost_per_token_above_128k_tokens":2e-6,"output_cost_per_token_above_128k_tokens":4e-6,"cache_read_input_token_cost_above_128k_tokens":5e-7}}`,
			threshold: 128_000,
			baseIn:    1e-6, baseOut: 2e-6, tierIn: 2e-6, tierOut: 4e-6, tierRead: 5e-7,
		},
		{
			name:      "above_256k",
			raw:       `{"m":{"input_cost_per_token":1e-6,"output_cost_per_token":2e-6,"input_cost_per_token_above_256k_tokens":3e-6,"output_cost_per_token_above_256k_tokens":6e-6,"cache_read_input_token_cost_above_256k_tokens":6e-7}}`,
			threshold: 256_000,
			baseIn:    1e-6, baseOut: 2e-6, tierIn: 3e-6, tierOut: 6e-6, tierRead: 6e-7,
		},
		{
			name:      "above_272k",
			raw:       `{"m":{"input_cost_per_token":1e-5,"output_cost_per_token":5e-5,"input_cost_per_token_above_272k_tokens":2e-5,"output_cost_per_token_above_272k_tokens":7.5e-5,"cache_read_input_token_cost_above_272k_tokens":2e-6}}`,
			threshold: 272_000,
			baseIn:    1e-5, baseOut: 5e-5, tierIn: 2e-5, tierOut: 7.5e-5, tierRead: 2e-6,
		},
		{
			name:      "above_512k",
			raw:       `{"m":{"input_cost_per_token":3e-7,"output_cost_per_token":1.2e-6,"input_cost_per_token_above_512k_tokens":6e-7,"output_cost_per_token_above_512k_tokens":2.4e-6,"cache_read_input_token_cost_above_512k_tokens":1.2e-7}}`,
			threshold: 512_000,
			baseIn:    3e-7, baseOut: 1.2e-6, tierIn: 6e-7, tierOut: 2.4e-6, tierRead: 1.2e-7,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			models, err := loadLiteLLM([]byte(tc.raw), true, nil)
			if err != nil {
				t.Fatalf("loadLiteLLM: %v", err)
			}
			db := New(models, nil)
			// At the boundary (<= threshold), base rates apply.
			gotAt, ok := db.CalculateCost("m", tc.threshold, 1000, CostOptions{})
			wantAt := float64(tc.threshold)*tc.baseIn + 1000*tc.baseOut
			if !ok || math.Abs(gotAt-wantAt) > 1e-9 {
				t.Fatalf("at threshold %d: got=(%.9f, %v) want=%.9f", tc.threshold, gotAt, ok, wantAt)
			}
			// Above the boundary (> threshold), replacement tier rates apply for the whole request.
			over := tc.threshold + 1
			gotOver, ok := db.CalculateCost("m", over, 1000, CostOptions{ReadTokens: 1000})
			wantOver := float64(over-1000)*tc.tierIn + 1000*tc.tierRead + 1000*tc.tierOut
			if !ok || math.Abs(gotOver-wantOver) > 1e-9 {
				t.Fatalf("above threshold %d: got=(%.9f, %v) want=%.9f", over, gotOver, ok, wantOver)
			}
		})
	}
}

func TestFlatAboveThresholdNegativeRateRejected(t *testing.T) {
	raw := []byte(`{"bad":{"input_cost_per_token":1e-6,"output_cost_per_token":2e-6,"input_cost_per_token_above_272k_tokens":-1e-6}}`)
	models, err := loadLiteLLM(raw, true, nil)
	if err != nil {
		t.Fatalf("loadLiteLLM: %v", err)
	}
	if _, ok := models["bad"]; ok {
		t.Fatal("expected entry with negative above_272k rate to be rejected")
	}
}

func TestBundledAboveThresholdModelsPriceAtLongContext(t *testing.T) {
	db := New(BundledModels, nil)
	// azure_ai/gpt-6-astra defines base $10/$50 per MTok and above-272k $20/$75 per MTok.
	costBase, ok := db.CalculateCost("azure_ai/gpt-6-astra", 272_000, 1_000, CostOptions{})
	if !ok {
		t.Fatal("azure_ai/gpt-6-astra missing from bundled models")
	}
	costOver, ok := db.CalculateCost("azure_ai/gpt-6-astra", 272_001, 1_000, CostOptions{})
	if !ok {
		t.Fatal("azure_ai/gpt-6-astra above-272k lookup failed")
	}
	if costOver <= costBase*1.5 {
		t.Fatalf("expected above-272k tier step for azure_ai/gpt-6-astra: at272k=%.6f over272k=%.6f", costBase, costOver)
	}
}
