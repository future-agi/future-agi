package server

import (
	"context"
	"errors"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// recordProviderOutcome samples only the operator's actual upstream instance.
// Org instances can share its routing ID but have different credentials/endpoints,
// so their failures (a revoked org key, say) never reach shared health or weights.
// Cache hits, policy refusals and calls their caller ended, by leaving or by its
// own time limit (models.CallEndedByCaller), are not upstream outcomes;
// nor is a gateway tool refusal, or any other error that the adapter raised before
// it sent anything (models.NotSent).
// A failed call's duration feeds only the least-latency tracker, as a penalty
// that never lowers its average, so least-latency moves off a provider that
// starts failing. Adaptive scoring uses successful calls' latency only: a
// call that fails fast says nothing about how fast the provider serves.
func (h *Handlers) recordProviderOutcome(ctx context.Context, provider providers.Provider, elapsed time.Duration, err error) {
	// Adapters may normalize cancellation to an API timeout without an Unwrap.
	if h.healthMonitor == nil || h.registry == nil || models.CallEndedByCaller(ctx, err) || errors.Is(err, context.Canceled) {
		return
	}
	if routing.IsGatewayToolRefusal(err) || models.NotSent(err) || routing.IsModelOrPolicyRefusal(err) {
		return
	}
	base, ok := h.registry.GetProvider(provider.ID())
	if !ok || base != provider {
		return
	}
	if err != nil {
		h.healthMonitor.RecordFailureLatency(provider.ID(), elapsed)
		h.healthMonitor.RecordErrorWithSecrets(provider.ID(), err, models.LogSecretsFromContext(ctx)...)
		return
	}
	h.healthMonitor.RecordLatency(provider.ID(), elapsed)
	h.healthMonitor.RecordSuccess(provider.ID())
}

func (h *Handlers) callChatProvider(ctx context.Context, provider providers.Provider, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	start := time.Now()
	resp, err := provider.ChatCompletion(ctx, req)
	providerLatency := time.Since(start)
	if doneAt, ok := answer.ProviderDone(ctx); ok && !doneAt.Before(start) {
		providerLatency = doneAt.Sub(start)
	}
	h.recordProviderOutcome(ctx, provider, providerLatency, err)
	return resp, err
}
