package cost

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestImageReportedCost_OpenRouterAndBYOK(t *testing.T) {
	t.Parallel()
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	p.SetReportedCostVendors(func(*models.RequestContext) string { return "openrouter" })

	t.Run("provider reported cost in usage.cost", func(t *testing.T) {
		var resp models.ImageResponse
		raw := `{"created":1700000000,"data":[{"url":"https://img.example/1.jpg"}],"usage":{"input_tokens":0,"output_tokens":0,"total_tokens":0,"cost":0.034592}}`
		if err := json.Unmarshal([]byte(raw), &resp); err != nil {
			t.Fatalf("unmarshal: %v", err)
		}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "image"
		rc.Model = "google/gemini-nano-banana-3"
		rc.Provider = "openrouter"
		rc.ImageRequest = &models.ImageRequest{Model: rc.Model, Prompt: "a tiny blue dot"}
		rc.ImageResponse = &resp

		p.ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost_source"] != CostSourceProviderReported {
			t.Fatalf("cost_source = %q, want %q", rc.Metadata["cost_source"], CostSourceProviderReported)
		}
		if rc.Metadata["cost"] != "0.034592" {
			t.Fatalf("cost = %q, want 0.034592", rc.Metadata["cost"])
		}
	})

	t.Run("openrouter BYOK upstream_inference_cost", func(t *testing.T) {
		var resp models.ImageResponse
		raw := `{"created":1700000000,"data":[{"b64_json":"AAAA"}],"usage":{"is_byok":true,"cost":0.001,"cost_details":{"upstream_inference_cost":0.035}}}`
		if err := json.Unmarshal([]byte(raw), &resp); err != nil {
			t.Fatalf("unmarshal: %v", err)
		}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "image"
		rc.Model = "google/gemini-nano-banana-3"
		rc.Provider = "openrouter"
		rc.ImageRequest = &models.ImageRequest{Model: rc.Model, Prompt: "a tiny blue dot"}
		rc.ImageResponse = &resp

		p.ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost_source"] != CostSourceProviderReported {
			t.Fatalf("cost_source = %q, want %q", rc.Metadata["cost_source"], CostSourceProviderReported)
		}
		if rc.Metadata["cost"] != "0.035000" {
			t.Fatalf("cost = %q, want 0.035000", rc.Metadata["cost"])
		}
		if rc.Metadata[MetadataIsBYOK] != "true" {
			t.Fatalf("cost_is_byok = %q, want true", rc.Metadata[MetadataIsBYOK])
		}
	})

	t.Run("falls back to modeldb per-image price card when no reported cost", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "image"
		rc.Model = "dall-e-3"
		rc.Provider = "openai"
		rc.ImageRequest = &models.ImageRequest{Model: "dall-e-3", Prompt: "cat", Size: "1024x1024", Quality: "standard"}
		rc.ImageResponse = &models.ImageResponse{Created: 1, Data: []models.ImageData{{URL: "https://img.example/2.jpg"}}}

		p.ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost_source"] != CostSourceCatalogue {
			t.Fatalf("cost_source = %q, want %q", rc.Metadata["cost_source"], CostSourceCatalogue)
		}
		if rc.Metadata["cost"] == "" || rc.Metadata["cost"] == "0.000000" {
			t.Fatalf("expected non-zero catalogue cost, got %q", rc.Metadata["cost"])
		}
	})
}
