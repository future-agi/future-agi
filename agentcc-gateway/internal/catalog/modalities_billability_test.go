package catalog

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

func TestNonChatModalitiesManagedBillable(t *testing.T) {
	// Dedicated per-image model on Vercel/PriceCard is managed-billable;
	// OpenRouter per-image-token model without CAT2 stays unbillable.
	imgVercel := &Model{ID: "bfl/flux-3-image", Mode: modeldb.ModeImageGeneration, Prices: Prices{Image: 0.048},
		Endpoints: []Endpoint{{Source: SourceVercel, Prices: Prices{Image: 0.048}}}}
	if !imgVercel.ManagedBillable(SourceVercel) {
		t.Error("vercel per-image model should be ManagedBillable")
	}
	imgPriceCard := &Model{ID: "flux-pro", OutputModalities: []string{"image"}, Prices: Prices{Image: 0.04},
		Endpoints: []Endpoint{{Source: SourcePriceCard, Prices: Prices{Image: 0.04}}}}
	if !imgPriceCard.ManagedBillable(SourcePriceCard) {
		t.Error("price_card per-image model should be ManagedBillable")
	}
	imgOR := &Model{ID: "google/gemini-3-pro-image", OutputModalities: []string{"image"}, Prices: Prices{Image: 2e-6},
		Endpoints: []Endpoint{{Source: SourceOpenRouter, Prices: Prices{Image: 2e-6}}}}
	if imgOR.ManagedBillable(SourceOpenRouter) {
		t.Error("openrouter ImagePerToken image-only model must stay unbillable")
	}

	// Audio-only transcription model.
	trans := &Model{ID: "acme/whisper", Mode: modeldb.ModeAudioTranscription, Prices: Prices{Audio: 0.0001},
		Endpoints: []Endpoint{{Source: SourcePriceCard, Prices: Prices{Audio: 0.0001}}}}
	if !trans.ManagedBillable(SourcePriceCard) {
		t.Error("audio-only transcription model should be ManagedBillable")
	}

	// Chat model with image-only price stays strictly unbillable.
	chatImg := &Model{ID: "acme/chat", Mode: modeldb.ModeChat, Prices: Prices{Image: 0.04}}
	if chatImg.ManagedBillable(SourcePriceCard) {
		t.Error("chat model with image-only price must not be ManagedBillable")
	}

	// Unpriced stays unbillable.
	unpriced := &Model{ID: "bfl/flux-unpriced", Mode: modeldb.ModeImageGeneration, Unpriced: true}
	if unpriced.ManagedBillable(SourceVercel) {
		t.Error("unpriced image model must not be ManagedBillable")
	}
}
