package cost

import (
	"context"
	"encoding/json"
	"math"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOrgCustomZeroRateEmitsZeroCostAndOrgCustomSource(t *testing.T) {
	t.Parallel()

	db := modeldb.New(modeldb.BundledModels, nil)

	t.Run("chat_completion_responses_all_zero", func(t *testing.T) {
		t.Parallel()
		for _, endpoint := range []string{"", "chat", "completion", "responses"} {
			t.Run("endpoint_"+endpoint, func(t *testing.T) {
				t.Parallel()
				store := tenant.NewStore()
				store.Set("org-zero", &tenant.OrgConfig{
					CostTracking: &tenant.CostTrackingConfig{
						Enabled: true,
						CustomPricing: map[string]*tenant.CustomPricing{
							"gpt-4o-mini": {InputPerMTok: 0, OutputPerMTok: 0},
						},
					},
				})
				p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
				rc := newRC("gpt-4o-mini", 1000, 500)
				rc.EndpointType = endpoint
				rc.Metadata[tenant.MetadataKeyOrgID] = "org-zero"

				p.ProcessResponse(context.Background(), rc)

				if got := rc.Metadata["cost"]; got != "0.000000" {
					t.Fatalf("cost = %q, want 0.000000", got)
				}
				if got := rc.Metadata["cost_source"]; got != CostSourceOrgCustom {
					t.Fatalf("cost_source = %q, want %q", got, CostSourceOrgCustom)
				}
			})
		}
	})

	t.Run("embedding_zero_rate", func(t *testing.T) {
		t.Parallel()
		store := tenant.NewStore()
		store.Set("org-zero", &tenant.OrgConfig{
			CostTracking: &tenant.CostTrackingConfig{
				Enabled: true,
				CustomPricing: map[string]*tenant.CustomPricing{
					"text-embedding-3-small": {InputPerMTok: 0, OutputPerMTok: 5},
				},
			},
		})
		p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
		rc := &models.RequestContext{
			Model:        "text-embedding-3-small",
			EndpointType: "embedding",
			EmbeddingResponse: &models.EmbeddingResponse{
				Usage: &models.EmbeddingUsage{PromptTokens: 2000, TotalTokens: 2000},
			},
			Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-zero"},
			Timings:  make(map[string]time.Duration),
		}

		p.ProcessResponse(context.Background(), rc)

		if got := rc.Metadata["cost"]; got != "0.000000" {
			t.Fatalf("cost = %q, want 0.000000", got)
		}
		if got := rc.Metadata["cost_source"]; got != CostSourceOrgCustom {
			t.Fatalf("cost_source = %q, want %q", got, CostSourceOrgCustom)
		}
	})

	t.Run("decision_zero_rate", func(t *testing.T) {
		t.Parallel()
		store := tenant.NewStore()
		store.Set("org-zero", &tenant.OrgConfig{
			CostTracking: &tenant.CostTrackingConfig{
				Enabled: true,
				CustomPricing: map[string]*tenant.CustomPricing{
					"typesafe/jev-latest": {InputPerMTok: 0, OutputPerMTok: 0},
				},
			},
		})
		p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
		rc := decisionRC("typesafe/jev-latest", "jev-latest", "jev-1.13.0", 1_000_000, 0)
		rc.Provider = "typesafe"
		rc.Metadata[tenant.MetadataKeyOrgID] = "org-zero"

		p.ProcessResponse(context.Background(), rc)

		if got := rc.Metadata["cost"]; got != "0.000000" {
			t.Fatalf("cost = %q, want 0.000000", got)
		}
		if got := rc.Metadata["cost_source"]; got != CostSourceOrgCustom {
			t.Fatalf("cost_source = %q, want %q", got, CostSourceOrgCustom)
		}
	})

	t.Run("single_side_zero_rate_and_resolved_model_fallback", func(t *testing.T) {
		t.Parallel()
		store := tenant.NewStore()
		store.Set("org-zero", &tenant.OrgConfig{
			CostTracking: &tenant.CostTrackingConfig{
				Enabled: true,
				CustomPricing: map[string]*tenant.CustomPricing{
					"gpt-4o-mini": {InputPerMTok: 0, OutputPerMTok: 4.0},
				},
			},
		})
		p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
		rc := newRC("gpt-4o-mini", 1000, 0)
		rc.ResolvedModel = "gpt-4o-mini-2024-07-18"
		rc.Response.Usage.PromptTokensDetails = models.CachedTokensDetails(400)
		rc.Metadata[tenant.MetadataKeyOrgID] = "org-zero"

		p.ProcessResponse(context.Background(), rc)

		if got := rc.Metadata["cost"]; got != "0.000000" {
			t.Fatalf("cost = %q, want 0.000000", got)
		}
		if got := rc.Metadata["cost_source"]; got != CostSourceOrgCustom {
			t.Fatalf("cost_source = %q, want %q", got, CostSourceOrgCustom)
		}
	})

	t.Run("org_zero_rate_wins_over_provider_reported_cost", func(t *testing.T) {
		t.Parallel()
		store := tenant.NewStore()
		store.Set("org-zero", &tenant.OrgConfig{
			CostTracking: &tenant.CostTrackingConfig{
				Enabled: true,
				CustomPricing: map[string]*tenant.CustomPricing{
					"sonar": {InputPerMTok: 0, OutputPerMTok: 0},
				},
			},
		})
		p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
		p.SetReportedCostVendors(func(*models.RequestContext) string { return "perplexity" })

		rc := newRC("sonar", 1000, 500)
		rc.Provider = "perplexity"
		rc.Metadata[tenant.MetadataKeyOrgID] = "org-zero"
		if err := json.Unmarshal(
			[]byte(`{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500,"cost":{"currency":"USD","total_cost":0.0053}}`),
			rc.Response.Usage,
		); err != nil {
			t.Fatal(err)
		}

		p.ProcessResponse(context.Background(), rc)

		if got := rc.Metadata["cost"]; got != "0.000000" {
			t.Fatalf("cost = %q, want 0.000000", got)
		}
		if got := rc.Metadata["cost_source"]; got != CostSourceOrgCustom {
			t.Fatalf("cost_source = %q, want %q", got, CostSourceOrgCustom)
		}
		if _, ok := rc.Metadata[MetadataReportedUnit]; ok {
			t.Fatalf("unexpected reported unit metadata: %v", rc.Metadata)
		}
	})
}

func TestOrgCustomZeroRateMissingUsageOrInvalidRateNotRecorded(t *testing.T) {
	t.Parallel()

	db := testDB()

	cases := []struct {
		name           string
		pricing        *tenant.CustomPricing
		setup          func() *models.RequestContext
		wantCostSource string
	}{
		{
			name:    "chat_nil_response",
			pricing: &tenant.CustomPricing{InputPerMTok: 0, OutputPerMTok: 0},
			setup: func() *models.RequestContext {
				return &models.RequestContext{
					Model:    "gpt-4o-mini",
					Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-zero"},
					Timings:  make(map[string]time.Duration),
				}
			},
		},
		{
			name:           "chat_nil_usage",
			pricing:        &tenant.CustomPricing{InputPerMTok: 0, OutputPerMTok: 0},
			wantCostSource: CostSourceUnpriced,
			setup: func() *models.RequestContext {
				return &models.RequestContext{
					Model:    "gpt-4o-mini",
					Response: &models.ChatCompletionResponse{},
					Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-zero"},
					Timings:  make(map[string]time.Duration),
				}
			},
		},
		{
			name:    "embedding_nil_response",
			pricing: &tenant.CustomPricing{InputPerMTok: 0, OutputPerMTok: 0},
			setup: func() *models.RequestContext {
				return &models.RequestContext{
					Model:        "gpt-4o-mini",
					EndpointType: "embedding",
					Metadata:     map[string]string{tenant.MetadataKeyOrgID: "org-zero"},
					Timings:      make(map[string]time.Duration),
				}
			},
		},
		{
			name:           "embedding_nil_usage",
			pricing:        &tenant.CustomPricing{InputPerMTok: 0, OutputPerMTok: 0},
			wantCostSource: CostSourceUnpriced,
			setup: func() *models.RequestContext {
				return &models.RequestContext{
					Model:             "gpt-4o-mini",
					EndpointType:      "embedding",
					EmbeddingResponse: &models.EmbeddingResponse{},
					Metadata:          map[string]string{tenant.MetadataKeyOrgID: "org-zero"},
					Timings:           make(map[string]time.Duration),
				}
			},
		},
		{
			name:    "negative_input_rate",
			pricing: &tenant.CustomPricing{InputPerMTok: -1, OutputPerMTok: 0},
			setup: func() *models.RequestContext {
				rc := newRC("gpt-4o-mini", 1000, 500)
				rc.Metadata[tenant.MetadataKeyOrgID] = "org-zero"
				return rc
			},
		},
		{
			name:    "nan_output_rate",
			pricing: &tenant.CustomPricing{InputPerMTok: 0, OutputPerMTok: math.NaN()},
			setup: func() *models.RequestContext {
				rc := newRC("gpt-4o-mini", 1000, 500)
				rc.Metadata[tenant.MetadataKeyOrgID] = "org-zero"
				return rc
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			store := tenant.NewStore()
			store.Set("org-zero", &tenant.OrgConfig{
				CostTracking: &tenant.CostTrackingConfig{
					Enabled:       true,
					CustomPricing: map[string]*tenant.CustomPricing{"gpt-4o-mini": tc.pricing},
				},
			})
			p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
			rc := tc.setup()

			p.ProcessResponse(context.Background(), rc)

			if _, ok := rc.Metadata["cost"]; ok {
				t.Fatalf("unexpected cost metadata: %v", rc.Metadata)
			}
			if got := rc.Metadata["cost_source"]; got != tc.wantCostSource {
				t.Fatalf("Metadata[cost_source] = %q, want %q", got, tc.wantCostSource)
			}
		})
	}
}
