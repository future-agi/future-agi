package cost

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestManagedNonChatModalitySettlement(t *testing.T) {
	newPlugin := func(cards map[string]models.PriceCard) *Plugin {
		db := modeldb.New(nil, nil)
		p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
		p.SetManagedMarkup(5)
		p.SetPricer(NewPricer(func() *modeldb.ModelDB { return db }, func() models.PriceLookup {
			return func(_, model, _ string) (models.PriceCard, bool) {
				c, ok := cards[model]
				return c, ok
			}
		}))
		return p
	}

	t.Run("image per-image card with 5% markup", func(t *testing.T) {
		p := newPlugin(map[string]models.PriceCard{
			"flux-pro": {Image: 0.04, Source: models.PriceSourceCatalog},
		})
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "image"
		rc.Provider = "managed-p"
		rc.Model = "flux-pro"
		rc.Metadata["billing_mode"] = models.BillingModeManaged
		rc.ImageRequest = &models.ImageRequest{Model: "flux-pro", Prompt: "cat"}
		rc.ImageResponse = &models.ImageResponse{Data: []models.ImageData{{URL: "https://x"}, {URL: "https://y"}}}
		p.ProcessResponse(context.Background(), rc)
		// 2 * $0.04 = 80000 micros upstream; +5% = 84000 micros billed
		if rc.Billing.UpstreamMicros != 80000 || rc.Billing.BilledMicros != 84000 {
			t.Fatalf("upstream=%d billed=%d, want 80000/84000", rc.Billing.UpstreamMicros, rc.Billing.BilledMicros)
		}
	})

	t.Run("image ImagePerToken stays unpriced on managed", func(t *testing.T) {
		p := newPlugin(map[string]models.PriceCard{
			"gemini-img": {Prompt: 2e-6, Completion: 1e-5, Image: 2e-6, ImagePerToken: true, Source: models.PriceSourceCatalog},
		})
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "image"
		rc.Provider = "openrouter"
		rc.Model = "gemini-img"
		rc.Metadata["billing_mode"] = models.BillingModeManaged
		rc.ImageRequest = &models.ImageRequest{Model: "gemini-img", Prompt: "cat"}
		rc.ImageResponse = &models.ImageResponse{Data: []models.ImageData{{URL: "https://x"}}}
		p.ProcessResponse(context.Background(), rc)
		if rc.Billing.BilledMicros != 0 || rc.Metadata["cost_source"] != string(models.CostSourceUnpriced) {
			t.Fatalf("billed=%d source=%q, want 0/unpriced", rc.Billing.BilledMicros, rc.Metadata["cost_source"])
		}
	})

	t.Run("speech per-character card with markup", func(t *testing.T) {
		p := newPlugin(map[string]models.PriceCard{
			"tts-1": {Prompt: 0.000015, Source: models.PriceSourceCatalog},
		})
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "speech"
		rc.Provider = "managed-p"
		rc.Model = "tts-1"
		rc.Metadata["billing_mode"] = models.BillingModeManaged
		rc.Metadata["input_characters"] = "1000"
		rc.SpeechRequest = &models.SpeechRequest{Model: "tts-1", Input: "x"}
		p.ProcessResponse(context.Background(), rc)
		// 1000 * $0.000015 = $0.015 = 15000 micros; +5% = 15750 micros
		if rc.Billing.UpstreamMicros != 15000 || rc.Billing.BilledMicros != 15750 {
			t.Fatalf("upstream=%d billed=%d, want 15000/15750", rc.Billing.UpstreamMicros, rc.Billing.BilledMicros)
		}
	})

	t.Run("transcription per-second card", func(t *testing.T) {
		p := newPlugin(map[string]models.PriceCard{
			"whisper-1": {Audio: 0.0001, Source: models.PriceSourceCatalog},
		})
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "transcription"
		rc.Provider = "managed-p"
		rc.Model = "whisper-1"
		rc.Metadata["billing_mode"] = models.BillingModeManaged
		rc.Metadata["audio_seconds"] = "12.000000"
		rc.TranscriptionResp = &models.TranscriptionResponse{Text: "hi"}
		p.ProcessResponse(context.Background(), rc)
		// 12 * $0.0001 = 1200 micros; +5% = 1260 micros
		if rc.Billing.UpstreamMicros != 1200 || rc.Billing.BilledMicros != 1260 {
			t.Fatalf("upstream=%d billed=%d, want 1200/1260", rc.Billing.UpstreamMicros, rc.Billing.BilledMicros)
		}
	})

	t.Run("transcription token-priced card", func(t *testing.T) {
		p := newPlugin(map[string]models.PriceCard{
			"gpt-4o-transcribe": {Prompt: 2e-6, Completion: 1e-5, Source: models.PriceSourceCatalog},
		})
		tr, err := models.NewTranscriptionResponse([]byte(`{"text":"hello","usage":{"input_tokens":500,"output_tokens":100}}`), "application/json")
		if err != nil {
			t.Fatal(err)
		}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "transcription"
		rc.Provider = "managed-p"
		rc.Model = "gpt-4o-transcribe"
		rc.Metadata["billing_mode"] = models.BillingModeManaged
		rc.TranscriptionResp = tr
		p.ProcessResponse(context.Background(), rc)
		// 500*2 + 100*10 = 2000 micros; +5% = 2100 micros
		if rc.Billing.UpstreamMicros != 2000 || rc.Billing.BilledMicros != 2100 {
			t.Fatalf("upstream=%d billed=%d, want 2000/2100", rc.Billing.UpstreamMicros, rc.Billing.BilledMicros)
		}
	})

	t.Run("rerank input-token card and reported cost", func(t *testing.T) {
		p := newPlugin(map[string]models.PriceCard{
			"rerank-v3": {Prompt: 1e-6, Source: models.PriceSourceCatalog},
		})
		var rr models.RerankResponse
		if err := json.Unmarshal([]byte(`{"id":"r1","results":[],"usage":{"prompt_tokens":400}}`), &rr); err != nil {
			t.Fatal(err)
		}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "rerank"
		rc.Provider = "managed-p"
		rc.Model = "rerank-v3"
		rc.Metadata["billing_mode"] = models.BillingModeManaged
		rc.RerankRequest = &models.RerankRequest{Model: "rerank-v3", Query: "q", Documents: []string{"d"}}
		rc.RerankResponse = &rr
		p.ProcessResponse(context.Background(), rc)
		// 400*1e-6 = 400 micros; +5% = 420 micros
		if rc.Billing.UpstreamMicros != 400 || rc.Billing.BilledMicros != 420 {
			t.Fatalf("upstream=%d billed=%d, want 400/420", rc.Billing.UpstreamMicros, rc.Billing.BilledMicros)
		}
	})

	t.Run("embedding upstream reported cost honored on managed", func(t *testing.T) {
		p := newPlugin(map[string]models.PriceCard{
			"text-embedding-3-small": {Prompt: 2e-8, Source: models.PriceSourceCatalog},
		})
		var eu models.EmbeddingUsage
		if err := json.Unmarshal([]byte(`{"prompt_tokens":100,"total_tokens":100,"cost":0.001}`), &eu); err != nil {
			t.Fatal(err)
		}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "embedding"
		rc.Provider = "openrouter"
		rc.Model = "text-embedding-3-small"
		rc.Metadata["billing_mode"] = models.BillingModeManaged
		rc.EmbeddingRequest = &models.EmbeddingRequest{Model: "text-embedding-3-small"}
		rc.EmbeddingResponse = &models.EmbeddingResponse{Usage: &eu}
		p.ProcessResponse(context.Background(), rc)
		// Reported $0.001 = 1000 micros; +5% = 1050 micros
		if rc.Billing.UpstreamMicros != 1000 || rc.Billing.BilledMicros != 1050 || rc.Metadata["cost_source"] != string(models.CostSourceProviderReported) {
			t.Fatalf("upstream=%d billed=%d source=%q, want 1000/1050/provider_reported", rc.Billing.UpstreamMicros, rc.Billing.BilledMicros, rc.Metadata["cost_source"])
		}
	})
}

func TestManagedRerankMultiUnitSearchBillingAndKindSecondsTokenCard(t *testing.T) {
	t.Run("rerank multi-unit >100 documents multiplies per-request search unit price", func(t *testing.T) {
		p := New(true, nil, nil, nil)
		p.SetManagedMarkup(5)
		p.SetPricer(NewPricer(nil, func() models.PriceLookup {
			return func(providerID, model, endpointID string) (models.PriceCard, bool) {
				if model == "rerank-v3.5" {
					return models.PriceCard{Request: 0.002, Source: models.PriceSourceCatalog}, true
				}
				return models.PriceCard{}, false
			}
		}))
		docs := make([]string, 250) // ceil(250/100) = 3 search units
		for i := range docs {
			docs[i] = "doc"
		}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "rerank"
		rc.Provider = "managed-cohere"
		rc.Model = "rerank-v3.5"
		rc.Metadata["billing_mode"] = models.BillingModeManaged
		rc.RerankRequest = &models.RerankRequest{Model: "rerank-v3.5", Query: "q", Documents: docs}
		rc.RerankResponse = &models.RerankResponse{ID: "r-multi"}
		p.ProcessResponse(context.Background(), rc)
		// 3 units * $0.002 = $0.006 = 6000 micros; +5% = 6300 micros
		if rc.Billing.UpstreamMicros != 6000 || rc.Billing.BilledMicros != 6300 {
			t.Fatalf("multi-unit rerank: upstream=%d billed=%d, want 6000/6300", rc.Billing.UpstreamMicros, rc.Billing.BilledMicros)
		}
	})

	t.Run("cardPrices kindSeconds accepts token-priced transcription card", func(t *testing.T) {
		tokenCard := models.PriceCard{Prompt: 2e-6, Completion: 10e-6, Source: models.PriceSourceCatalog}
		if !cardPrices(tokenCard, kindSeconds) {
			t.Fatal("cardPrices(tokenCard, kindSeconds) = false, want true (aligned with BillableForEndpoint transcription)")
		}
	})
}
