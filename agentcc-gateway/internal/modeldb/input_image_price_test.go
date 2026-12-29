package modeldb

import "testing"

// A card's Image is marked an input image price only when the model lists no
// output image price: a text request may drop an input image line, never an
// output one (the answer can hold images the request did not).
func TestPriceCardMarksAnInputImagePrice(t *testing.T) {
	db := bundledDB()
	cases := []struct {
		model               string
		wantInput, wantAlso bool
	}{
		{"openrouter/anthropic/claude-3-haiku", true, false}, // input_cost_per_image only
		{"gemini-3.1-pro-preview", false, false},             // output_cost_per_image
		{"deep-research-pro-preview-12-2025", false, true},   // both; the output price wins
	}
	for _, c := range cases {
		p, ok := db.Prices("", c.model)
		if !ok || !(p.Card.Image > 0) {
			t.Fatalf("%s: prices = %+v (ok %v), want an image price", c.model, p.Card, ok)
		}
		if p.Card.InputImage != c.wantInput {
			t.Errorf("%s: InputImage = %v (Image %v), want %v", c.model, p.Card.InputImage, p.Card.Image, c.wantInput)
		}
		if p.Card.AlsoInputImage != c.wantAlso {
			t.Errorf("%s: AlsoInputImage = %v, want %v", c.model, p.Card.AlsoInputImage, c.wantAlso)
		}
	}
}
