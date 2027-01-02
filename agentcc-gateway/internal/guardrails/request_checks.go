package guardrails

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ChecksOnRequests says whether a check reads the requests of an organization's key,
// and whether one can rewrite them. It does not know a request's own
// X-Guardrail-Policy, which can only turn checks off or make them block.
func (p *GuardrailPlugin) ChecksOnRequests(ctx context.Context, orgID, keyID string) (read, rewrite bool) {
	rc := &models.RequestContext{Metadata: map[string]string{"org_id": orgID, "auth_key_id": keyID}}
	keyPolicy, _, _ := p.resolvePolicy(rc) // refuses only a request's own policy
	rewrite = len(p.rewritingRequestChecks(rc, keyPolicy, policy.RequestPolicyNone)) > 0 || len(p.enforcedKeyChecks(ctx, rc, writtenToWire)) > 0
	return rewrite || p.checksTheRequest(rc) || p.SelectsKeyPolicies(rc), rewrite
}

// ReadsSelectedRequest says whether a policy of the key, a rule or a check of the
// organization is expected to read the selected view of a request of the key
// (models.RequestContext.SelectedGuardrailRequest). It is a hint for when to make the
// view, never for whether: a configuration that is published after it can add a reader,
// and the view is made for that one when it reads. That is later than in the handler,
// after the request has let the next body be decoded (models.LeaveBodyLine). The answer
// comes from what is published now: no request takes a snapshot here, and none is built
// or counted.
func (p *GuardrailPlugin) ReadsSelectedRequest(orgID, keyID string) bool {
	if p.engine.PreCount() > 0 && p.engine.readsInspectionRequest() {
		return true
	}
	if p.tenantStore == nil || orgID == "" {
		return false
	}
	snap := p.publishedOrgSnapshot(orgID)
	if snap == nil { // not built yet, or there is nothing to build it from
		cfg, _, _ := p.tenantStore.GetWithHash(orgID)
		return cfg != nil
	}
	if len(snap.guardrailConfig().KeyPoliciesFor(keyID)) > 0 {
		return true
	}
	reads := false
	p.eachCheckOf(snap, StagePre, func(_ string, _ *tenant.GuardrailCheck, g Guardrail) bool {
		reads = readsInspectionRequest(g)
		return !reads
	})
	return reads
}
