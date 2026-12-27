package server

import (
	"context"
	"errors"
	"net/http"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

type stubHopBudgetPlugin struct {
	refused map[string]bool
	checked []string
}

func (p *stubHopBudgetPlugin) Name() string  { return "stub-hop-budget" }
func (p *stubHopBudgetPlugin) Priority() int { return 1 }
func (p *stubHopBudgetPlugin) Enabled() bool { return true }
func (p *stubHopBudgetPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *stubHopBudgetPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *stubHopBudgetPlugin) CheckHop(_ context.Context, _ *models.RequestContext, _, model string) *models.APIError {
	p.checked = append(p.checked, model)
	if p.refused[model] {
		return models.ErrTooManyRequests("budget exceeded for " + model)
	}
	return nil
}

func TestScheduledFallbackSkipsExhaustedBudgetModelForNextEligible(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"p1": {BaseURL: "http://127.0.0.1:1", APIKey: "k1", APIFormat: "openai", Models: []string{"fb-exhausted"}},
		"p2": {BaseURL: "http://127.0.0.1:2", APIKey: "k2", APIFormat: "openai", Models: []string{"fb-eligible"}},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	hopPlugin := &stubHopBudgetPlugin{refused: map[string]bool{"fb-exhausted": true}}
	fallbacks := routing.NewModelFallbacks(map[string][]string{
		"primary-unavailable": {"fb-exhausted", "fb-eligible"},
	})
	h := NewHandlers(reg, pipeline.NewEngine(hopPlugin), 1<<20, 0, 0, nil, fallbacks, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, nil, nil, nil)

	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.Model = "primary-unavailable"
	rc.Request = &models.ChatCompletionRequest{Model: "primary-unavailable"}
	ctx := context.WithValue(context.Background(), scheduledDispatchKey{}, new(atomic.Bool))

	p, resolvedModel, resolveErr := h.resolveProvider(ctx, rc, nil, "primary-unavailable")
	if resolveErr != nil {
		t.Fatalf("resolveProvider returned error %v, want fallback fb-eligible", resolveErr)
	}
	if p == nil || p.ID() != "p2" || resolvedModel != "fb-eligible" {
		t.Fatalf("got provider=%v model=%q, want p2 / fb-eligible", p, resolvedModel)
	}
	if !rc.Flags.FallbackUsed || rc.FallbackModel != "fb-eligible" {
		t.Fatalf("FallbackUsed=%v FallbackModel=%q, want true / fb-eligible", rc.Flags.FallbackUsed, rc.FallbackModel)
	}
}

func TestScheduledFallbackReturnsBudgetRefusalWhenAllFallbacksExhausted(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"p1": {BaseURL: "http://127.0.0.1:1", APIKey: "k1", APIFormat: "openai", Models: []string{"fb-1"}},
		"p2": {BaseURL: "http://127.0.0.1:2", APIKey: "k2", APIFormat: "openai", Models: []string{"fb-2"}},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	hopPlugin := &stubHopBudgetPlugin{refused: map[string]bool{"fb-1": true, "fb-2": true}}
	fallbacks := routing.NewModelFallbacks(map[string][]string{
		"primary-unavailable": {"fb-1", "fb-2"},
	})
	h := NewHandlers(reg, pipeline.NewEngine(hopPlugin), 1<<20, 0, 0, nil, fallbacks, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, nil, nil, nil)

	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.Model = "primary-unavailable"
	rc.Request = &models.ChatCompletionRequest{Model: "primary-unavailable"}
	ctx := context.WithValue(context.Background(), scheduledDispatchKey{}, new(atomic.Bool))

	_, _, resolveErr := h.resolveProvider(ctx, rc, nil, "primary-unavailable")
	var apiErr *models.APIError
	if !errors.As(resolveErr, &apiErr) || apiErr.Status != http.StatusTooManyRequests {
		t.Fatalf("resolveProvider err = %v, want 429 budget refusal", resolveErr)
	}
}
