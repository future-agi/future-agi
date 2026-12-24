package cost

import (
	"context"
	"math"
	"strconv"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A chat model with a price per output image is held, for a call that asks
// for text, at the amount a text answer is recorded at. The two are found in
// different code: listedPrice drops the image price before the call, and
// withoutUnusedImageLine once the answer is known to hold no image.
func TestAModelThatCanDrawIsHeldAtTheRecordedPrice(t *testing.T) {
	const in, out = 1000, 100 // as imageLineRC
	for _, model := range []string{
		"gemini-3.1-pro-preview", "gemini-3.1-pro-preview-customtools", "deep-research-pro-preview-12-2025",
		"vertex_ai/gemini-3.1-pro-preview", "vertex_ai/gemini-3.1-pro-preview-customtools", "vertex_ai/deep-research-pro-preview-12-2025",
	} {
		p := bundledPlugin()
		rc := imageLineRC(t, "vertex_ai", model, textAnswer, "")
		price := p.AdmissionPrice(rc, models.AttemptPrimary, rc.Provider, model)
		held := in*price.Card.Prompt + out*price.Card.Completion
		p.ProcessResponse(context.Background(), rc)
		recorded, err := strconv.ParseFloat(rc.Metadata["cost"], 64)
		if err != nil || price.Basis != PerToken || !(held > 0) || math.Abs(held-recorded) > 1e-6 {
			t.Errorf("%s: held at $%f, recorded at %q", model, held, rc.Metadata["cost"])
		}
	}
}
