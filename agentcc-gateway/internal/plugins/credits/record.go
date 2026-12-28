package credits

import (
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// settlementOf is rc's managed-settlement-v1 record, from what routing,
// pricing and the hold recorded on rc.Billing. The generation id is the
// request id. The Ledger sets the kind.
func settlementOf(rc *models.RequestContext, org string) billing.Settlement {
	b := &rc.Billing
	rec := billing.Settlement{
		RequestID:              rc.RequestID,
		GenerationID:           rc.RequestID,
		OrgID:                  org,
		APIKeyID:               rc.Metadata["auth_key_id"],
		BilledMicros:           b.BilledMicros,
		UpstreamMicros:         b.UpstreamMicros,
		MarkupMicros:           b.MarkupMicros,
		MarkupBps:              b.MarkupBps,
		HoldMicros:             b.HoldMicros,
		LandedMicros:           b.LandedMicros,
		UpstreamFeeBps:         b.UpstreamFeeBps,
		ProcessingFeeBps:       b.ProcessingFeeBps,
		ServedUpstreamProvider: b.ServedUpstreamProvider,
		UpstreamKeyID:          b.UpstreamKeyID,
		Model:                  modelOf(rc),
		Provider:               rc.Provider,
		EndpointID:             b.EndpointID,
		CostSource:             string(b.CostSource),
		UsageEstimated:         b.UsageEstimated,
		Attempts:               attemptSummaries(rc.AttemptsSnapshot()),
		CatalogSnapshotID:      rc.Evidence.CatalogSnapshotID,
		PolicyVersion:          rc.Evidence.PolicyVersion,
		AgentRunID:             rc.Agent.RunID,
		AgentID:                rc.Agent.AgentID,
		TsMs:                   time.Now().UnixMilli(),
	}
	// The private authentication result is authoritative; metadata, ordinary
	// key workspaces and caller-supplied fields cannot populate this dimension.
	if identity := rc.InternalService; identity != nil && identity.OrgID == org {
		rec.WorkspaceID = identity.WorkspaceID
		rec.IdempotencyKey = b.IdempotencyKey
	}
	rec.InclusiveBindings = map[string]models.InclusiveIdentity{}
	for _, a := range rc.AttemptsSnapshot() {
		if a.Pricing != nil && a.Pricing.ReservePrice != nil && a.Pricing.ReservePrice.Inclusive != nil {
			rec.InclusiveBindings[a.FinancialID] = a.InclusiveIdentity
		}
	}
	if b.OwnedRequest || len(b.InclusiveOutcomes) > 0 {
		state := "provider_total"
		if b.UsageEstimated {
			state = "estimated_pending_reconciliation"
		}
		endpoint := b.EndpointID
		if endpoint == "" {
			endpoint = rc.Provider
		}
		rec.Dimensional = &billing.DimensionalReceipt{
			Contract: "openrouter-inclusive-r601-image-1", Model: modelOf(rc),
			Endpoint: endpoint, Snapshot: rc.Evidence.CatalogSnapshotID, State: state,
			Lines:             []billing.DimensionalLine{},
			InclusiveAttempts: append([]models.InclusiveAttempt(nil), b.InclusiveOutcomes...),
		}
	}
	return rec
}

// ShowSettlement writes s on rc as the cost of its request, for the request log.
func ShowSettlement(rc *models.RequestContext, s billing.Settlement) {
	b := &rc.Billing
	b.Mode, b.CredentialType = models.BillingModeManaged, models.CredentialManaged
	b.BilledMicros, b.UpstreamMicros, b.MarkupMicros, b.MarkupBps = s.BilledMicros, s.UpstreamMicros, s.MarkupMicros, s.MarkupBps
	b.LandedMicros, b.UpstreamFeeBps, b.ProcessingFeeBps = s.LandedMicros, s.UpstreamFeeBps, s.ProcessingFeeBps
	b.ServedUpstreamProvider, b.UpstreamKeyID, b.EndpointID = s.ServedUpstreamProvider, s.UpstreamKeyID, s.EndpointID
	b.CostSource, b.UsageEstimated = models.CostSource(s.CostSource), s.UsageEstimated
	publishCost(rc, b.CostSource)
}

// attemptSummaries are the record's compact attempts.
func attemptSummaries(attempts []models.Attempt) []billing.AttemptSummary {
	if len(attempts) == 0 {
		return nil
	}
	out := make([]billing.AttemptSummary, 0, len(attempts))
	for _, a := range attempts {
		out = append(out, billing.AttemptSummary{
			AttemptID:      a.AttemptID,
			Kind:           string(a.Kind),
			Provider:       a.Provider,
			Model:          a.Model,
			CredentialType: string(a.CredentialType),
			UpstreamMicros: a.UpstreamCostMicros,
			BilledMicros:   a.BilledCostMicros,
			Outcome:        string(a.Outcome),
		})
	}
	return out
}
