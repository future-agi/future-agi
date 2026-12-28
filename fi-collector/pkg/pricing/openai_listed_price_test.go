package pricing

import (
	"math"
	"testing"
)

// The price of https://developers.openai.com/api/docs/pricing, read on
// 2026-12-23. gpt-5.6 is another name of gpt-5.6-sol.
func TestEmbeddedPriceOfGPT56Sol(t *testing.T) {
	tbl, err := LoadTable("")
	if err != nil {
		t.Fatal(err)
	}
	for _, model := range []string{"gpt-5.6-sol", "gpt-5.6"} {
		if got, ok := tbl.Cost(model, 100_000, 1_000); !ok || math.Abs(got-0.53) > 1e-9 {
			t.Errorf("%s costs $%v (listed: %v), want $0.53", model, got, ok)
		}
	}
}
