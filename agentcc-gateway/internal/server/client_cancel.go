package server

import (
	"context"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// recordProviderSignals records the request's provider latency and health
// for routing, after the response, unless its caller ended it.
func (h *Handlers) recordProviderSignals(ctx context.Context, rc *models.RequestContext) {
	if models.EndedByCaller(ctx) {
		return
	}
	if router := h.registry.Router(); router != nil {
		if d, ok := rc.Timings["provider"]; ok {
			router.RecordLatency(rc.Provider, d-answer.Waited(ctx, time.Time{}))
		}
	}
	h.recordProviderHealth(rc)
}
