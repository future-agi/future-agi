package guardrails

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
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
