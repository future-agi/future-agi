package server

import (
	"context"
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
)

// LateCostPayer is what LogLateCost needs to know about rc's call. The request's tags
// are not in it: its own log entry has them, as far as its privacy lets it.
func (h *Handlers) LateCostPayer(rc *models.RequestContext) (json.RawMessage, error) {
	payer := payerOf(rc)
	payer.ResolvedModel = rc.ResolvedModel
	payer.Privacy = rc.Privacy
	if u := models.SnapshotAccountingUsage(rc.UsageForAccounting()); u != nil {
		u.MergeDetails() // only the raw details are saved
		payer.Usage = u
	}
	return json.Marshal(payer)
}

// LogLateCost logs s, what the call of payer was charged after it ended, with the
// tokens that the gateway had estimated: the provider tells only the cost. Nothing else
// counts it: the credits and the budgets have it already.
func (h *Handlers) LogLateCost(ctx context.Context, data json.RawMessage, s billing.Settlement) error {
	var payer responsePayer
	if err := json.Unmarshal(data, &payer); err != nil {
		return err
	}
	rc := payer.lateRequest()
	defer rc.Release()
	rc.EndpointType, rc.ResolvedModel, rc.Privacy = "chat", payer.ResolvedModel, payer.Privacy
	rc.Response = &models.ChatCompletionResponse{Model: payer.Model, Usage: payer.Usage} // as an answered call: status 200
	rc.Flags.SettlesPending = true
	s.UsageEstimated = s.UsageEstimated || payer.Usage != nil
	if s.BilledMicros <= 0 {
		// The platform prices the tokens of an entry without a cost, unless this says
		// that nothing is the cost.
		s.CostSource = string(models.CostSourceProviderReported)
	}
	creditsplugin.ShowSettlement(rc, s)
	if apiErr := h.engine.RunResponsePlugins(ctx, rc, "logging"); apiErr != nil {
		return apiErr
	}
	return nil
}
