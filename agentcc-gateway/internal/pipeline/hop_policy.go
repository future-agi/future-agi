package pipeline

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// HopPolicy is a request plugin that judges a request on a model it did not
// judge in ProcessRequest: a hop the request moves to after its first target
// (a gateway failover pick, a request or config model fallback). The hop must
// pass the same checks the first target passed (OME-1057): CheckHop refuses
// the request's move to model on providerID, or returns nil. A refused hop is
// skipped, never dispatched, and an allowed hop's spend is booked by the
// plugins' response stage as the request's is. One hop can be checked more than
// once, under several names or again for another provider, and also when it is
// not dispatched after all: CheckHop must not take counters or slots. A hold it
// takes must count once per request and model, and end with the request.
type HopPolicy interface {
	CheckHop(ctx context.Context, rc *models.RequestContext, providerID, model string) *models.APIError
}

// CheckHop runs every HopPolicy plugin, in priority order, on each of models
// (a hop's name and, through an alias, the model it is sent as), for a move
// to providerID, and returns the first refusal.
func (e *Engine) CheckHop(ctx context.Context, rc *models.RequestContext, providerID string, hopModels ...string) *models.APIError {
	if e == nil {
		return nil
	}
	for _, p := range e.plugins {
		hp, ok := p.(HopPolicy)
		if !ok {
			continue
		}
		for _, m := range hopModels {
			if m == "" {
				continue
			}
			if err := hp.CheckHop(ctx, rc, providerID, m); err != nil {
				return err
			}
		}
	}
	return nil
}
