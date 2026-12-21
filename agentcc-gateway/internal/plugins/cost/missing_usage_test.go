package cost

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestProcessResponse_MissingUsageMarksCostSourceUnpriced(t *testing.T) {
	t.Parallel()

	cases := []struct {
		name     string
		endpoint string
		model    string
		setup    func(rc *models.RequestContext)
	}{
		{
			name:     "default chat priced model",
			endpoint: "",
			model:    "gpt-4o",
			setup: func(rc *models.RequestContext) {
				rc.Response = &models.ChatCompletionResponse{Usage: nil}
			},
		},
		{
			name:     "chat unknown model",
			endpoint: "chat",
			model:    "custom-unlisted-model",
			setup: func(rc *models.RequestContext) {
				rc.Response = &models.ChatCompletionResponse{Usage: nil}
			},
		},
		{
			name:     "completion",
			endpoint: "completion",
			model:    "gpt-4o",
			setup: func(rc *models.RequestContext) {
				rc.Response = &models.ChatCompletionResponse{Usage: nil}
			},
		},
		{
			name:     "responses",
			endpoint: "responses",
			model:    "gpt-4o",
			setup: func(rc *models.RequestContext) {
				rc.Response = &models.ChatCompletionResponse{Usage: nil}
			},
		},
		{
			name:     "anthropic_messages",
			endpoint: "anthropic_messages",
			model:    "gpt-4o",
			setup: func(rc *models.RequestContext) {
				rc.Response = &models.ChatCompletionResponse{Usage: nil}
			},
		},
		{
			name:     "decision",
			endpoint: "decision",
			model:    "jev-latest",
			setup: func(rc *models.RequestContext) {
				rc.Response = &models.ChatCompletionResponse{Usage: nil}
			},
		},
		{
			name:     "embedding",
			endpoint: "embedding",
			model:    "text-embedding-3-small",
			setup: func(rc *models.RequestContext) {
				rc.EmbeddingResponse = &models.EmbeddingResponse{Usage: nil}
			},
		},
	}

	p := testPlugin()
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			rc := &models.RequestContext{
				Model:        tc.model,
				EndpointType: tc.endpoint,
				Metadata:     make(map[string]string),
				Timings:      make(map[string]time.Duration),
			}
			tc.setup(rc)

			p.ProcessResponse(context.Background(), rc)

			if _, ok := rc.Metadata["cost"]; ok {
				t.Fatalf("Metadata[cost] = %q, want unset when usage is missing", rc.Metadata["cost"])
			}
			if got := rc.Metadata["cost_source"]; got != CostSourceUnpriced {
				t.Fatalf("Metadata[cost_source] = %q, want %q", got, CostSourceUnpriced)
			}
		})
	}
}

func TestProcessResponse_MissingUsageWithOrgCustomPricing(t *testing.T) {
	t.Parallel()

	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{
		CostTracking: &tenant.CostTrackingConfig{
			Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{
				"gpt-4o":                 {InputPerMTok: 1.0, OutputPerMTok: 2.0},
				"text-embedding-3-small": {InputPerMTok: 0.5},
				"org-zero-model":         {},
			},
		},
	})
	db := testDB()
	p := New(true, func() *modeldb.ModelDB { return db }, store, nil)

	t.Run("chat missing usage", func(t *testing.T) {
		t.Parallel()
		rc := &models.RequestContext{
			Model:        "gpt-4o",
			EndpointType: "chat",
			Response:     &models.ChatCompletionResponse{Usage: nil},
			Metadata:     map[string]string{tenant.MetadataKeyOrgID: "org-1"},
			Timings:      make(map[string]time.Duration),
		}

		p.ProcessResponse(context.Background(), rc)

		if _, ok := rc.Metadata["cost"]; ok {
			t.Fatalf("Metadata[cost] = %q, want unset", rc.Metadata["cost"])
		}
		if got := rc.Metadata["cost_source"]; got != CostSourceUnpriced {
			t.Fatalf("Metadata[cost_source] = %q, want %q", got, CostSourceUnpriced)
		}
	})

	t.Run("embedding missing usage", func(t *testing.T) {
		t.Parallel()
		rc := &models.RequestContext{
			Model:             "text-embedding-3-small",
			EndpointType:      "embedding",
			EmbeddingResponse: &models.EmbeddingResponse{Usage: nil},
			Metadata:          map[string]string{tenant.MetadataKeyOrgID: "org-1"},
			Timings:           make(map[string]time.Duration),
		}

		p.ProcessResponse(context.Background(), rc)

		if _, ok := rc.Metadata["cost"]; ok {
			t.Fatalf("Metadata[cost] = %q, want unset", rc.Metadata["cost"])
		}
		if got := rc.Metadata["cost_source"]; got != CostSourceUnpriced {
			t.Fatalf("Metadata[cost_source] = %q, want %q", got, CostSourceUnpriced)
		}
	})

	t.Run("org zero-rate custom pricing with present usage records org_custom zero cost", func(t *testing.T) {
		t.Parallel()
		rc := &models.RequestContext{
			Model:        "org-zero-model",
			EndpointType: "chat",
			Response: &models.ChatCompletionResponse{
				Usage: &models.Usage{PromptTokens: 100, CompletionTokens: 50, TotalTokens: 150},
			},
			Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"},
			Timings:  make(map[string]time.Duration),
		}

		p.ProcessResponse(context.Background(), rc)

		if got := rc.Metadata["cost"]; got != "0.000000" {
			t.Fatalf("Metadata[cost] = %q, want %q", got, "0.000000")
		}
		if got := rc.Metadata["cost_source"]; got != string(models.CostSourceOrgCustom) {
			t.Fatalf("Metadata[cost_source] = %q, want %q", got, string(models.CostSourceOrgCustom))
		}
	})
}

func TestProcessResponse_NoResponseOrFailedRequestLeavesCostSourceUnset(t *testing.T) {
	t.Parallel()

	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{
		CostTracking: &tenant.CostTrackingConfig{
			Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{
				"gpt-4o": {InputPerMTok: 1.0, OutputPerMTok: 2.0},
			},
		},
	})
	db := testDB()
	p := New(true, func() *modeldb.ModelDB { return db }, store, nil)

	cases := []struct {
		name     string
		disabled bool
		build    func() *models.RequestContext
	}{
		{
			name: "chat nil response",
			build: func() *models.RequestContext {
				return &models.RequestContext{
					Model:    "gpt-4o",
					Metadata: make(map[string]string),
					Timings:  make(map[string]time.Duration),
				}
			},
		},
		{
			name: "embedding nil response",
			build: func() *models.RequestContext {
				return &models.RequestContext{
					Model:        "text-embedding-3-small",
					EndpointType: "embedding",
					Metadata:     make(map[string]string),
					Timings:      make(map[string]time.Duration),
				}
			},
		},
		{
			name: "decision nil response",
			build: func() *models.RequestContext {
				return &models.RequestContext{
					Model:        "jev-latest",
					EndpointType: "decision",
					Metadata:     make(map[string]string),
					Timings:      make(map[string]time.Duration),
				}
			},
		},
		{
			name: "chat response with error",
			build: func() *models.RequestContext {
				rc := &models.RequestContext{
					Model:    "gpt-4o",
					Response: &models.ChatCompletionResponse{Usage: nil},
					Metadata: make(map[string]string),
					Timings:  make(map[string]time.Duration),
				}
				rc.AddError(errors.New("upstream failed"))
				return rc
			},
		},
		{
			name: "chat response with timeout",
			build: func() *models.RequestContext {
				rc := &models.RequestContext{
					Model:    "gpt-4o",
					Response: &models.ChatCompletionResponse{Usage: nil},
					Metadata: make(map[string]string),
					Timings:  make(map[string]time.Duration),
				}
				rc.Flags.Timeout = true
				return rc
			},
		},
		{
			name: "org custom pricing nil response",
			build: func() *models.RequestContext {
				return &models.RequestContext{
					Model:    "gpt-4o",
					Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"},
					Timings:  make(map[string]time.Duration),
				}
			},
		},
		{
			name:     "disabled plugin with nil usage",
			disabled: true,
			build: func() *models.RequestContext {
				return &models.RequestContext{
					Model:    "gpt-4o",
					Response: &models.ChatCompletionResponse{Usage: nil},
					Metadata: make(map[string]string),
					Timings:  make(map[string]time.Duration),
				}
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			rc := tc.build()
			plugin := p
			if tc.disabled {
				plugin = disabledPlugin()
			}

			plugin.ProcessResponse(context.Background(), rc)

			if _, ok := rc.Metadata["cost"]; ok {
				t.Fatalf("Metadata[cost] = %q, want unset", rc.Metadata["cost"])
			}
			if got, ok := rc.Metadata["cost_source"]; ok {
				t.Fatalf("Metadata[cost_source] = %q, want unset", got)
			}
		})
	}
}

// Not parallel: it swaps the process-wide slog default to capture output.
func TestProcessResponse_MissingUsageDoesNotEmitUnpricedModelWarning(t *testing.T) {
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })

	rc := &models.RequestContext{
		Model:    "gpt-4o",
		Response: &models.ChatCompletionResponse{Usage: nil},
		Metadata: make(map[string]string),
		Timings:  make(map[string]time.Duration),
	}

	testPlugin().ProcessResponse(context.Background(), rc)

	if got := rc.Metadata["cost_source"]; got != CostSourceUnpriced {
		t.Fatalf("Metadata[cost_source] = %q, want %q", got, CostSourceUnpriced)
	}
	if buf.Len() > 0 {
		t.Fatalf("missing usage on a priced model must not emit a missing-price warning:\n%s", buf.String())
	}
}
