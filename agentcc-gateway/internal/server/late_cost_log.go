package server

import (
	"context"
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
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

// LogLateCost logs s, what the call of rec was charged after it ended, with the tokens
// that the gateway had estimated, as the provider tells only the cost. The tokens of a
// call without a settlement are those that the provider told before it ended. Nothing
// else counts it: the credits and the budgets have it already.
func (h *Handlers) LogLateCost(ctx context.Context, rec finalcost.Record, s billing.Settlement) error {
	var payer responsePayer
	if err := json.Unmarshal(rec.Payer, &payer); err != nil {
		return err
	}
	rc := payer.lateRequest()
	defer rc.Release()
	rc.EndpointType, rc.ResolvedModel, rc.Privacy = "chat", payer.ResolvedModel, payer.Privacy
	rc.Response = &models.ChatCompletionResponse{Model: payer.Model, Usage: payer.Usage} // as an answered call: status 200
	if rec.Unsettled {                                                                   // it has no entry of its own, and nobody knows its answer
		rc.Response, rc.ProviderUsage = nil, payer.Usage
		rc.AddError(models.ErrInternal("the call ended before it was settled"))
	}
	rc.Flags.SettlesPending = true
	s.UsageEstimated = s.UsageEstimated || payer.Usage != nil && !rec.Unsettled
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
